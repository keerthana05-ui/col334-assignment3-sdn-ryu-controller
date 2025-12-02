import json
import ipaddress
import networkx as nx

from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from ryu.ofproto import ofproto_v1_3
from ryu.lib.packet import packet, ethernet, ipv4, ether_types, arp
from ryu.controller.ofp_event import EventOFPPortDescStatsReply


def load_config(filename="p3_config.json"):
    with open(filename) as f:
        return json.load(f)


class L3ShortestPathController(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super(L3ShortestPathController, self).__init__(*args, **kwargs)
        self.config = load_config()
        self.hosts = self.config["hosts"]
        self.switches = self.config["switches"]
        self.links = self.config["links"]

        # Build graph
        self.net = nx.DiGraph()
        for sw in self.switches:
            self.net.add_node(sw["name"])
        for link in self.links:
            self.net.add_edge(link["src"], link["dst"], weight=link["cost"])
            self.net.add_edge(link["dst"], link["src"], weight=link["cost"])

        # quick lookups
        self.ip_to_mac = {host["ip"]: host["mac"] for host in self.hosts}
        self.ip_to_host = {host["ip"]: host for host in self.hosts}
        self.hostname_to_host = {host["name"]: host for host in self.hosts}

        # Mapping: switch_name -> {neighbor_name: openflow_port}
        self.sw_ofport = {}
        # Mapping: switch_name -> {subnet: (ip, mac, interface_name)}
        self.sw_intf_ips = {}

        self.flood_count = 0

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        datapath = ev.msg.datapath
        dpid = datapath.id
        sw = self.get_switch_by_dpid(dpid)
        if sw is None:
            self.logger.warning(f"SwitchFeatures from unknown dpid {dpid}")
            return

        # store interface IPs for proxy-ARP
        intf_ips = {}
        for iface in sw["interfaces"]:
            intf_ips[iface["subnet"]] = (iface["ip"], iface["mac"], iface["name"])
        self.sw_intf_ips[sw["name"]] = intf_ips

        parser = datapath.ofproto_parser
        # request port descriptions to build port mapping
        req = parser.OFPPortDescStatsRequest(datapath=datapath)
        datapath.send_msg(req)

        # table-miss to controller
        match = parser.OFPMatch()
        actions = [parser.OFPActionOutput(datapath.ofproto.OFPP_CONTROLLER,
                                          datapath.ofproto.OFPCML_NO_BUFFER)]
        self.add_flow(datapath, 0, match, actions)

        self.logger.info(f"Switch {sw['name']} with DPID {dpid} connected, requested port description.")

    @set_ev_cls(EventOFPPortDescStatsReply, MAIN_DISPATCHER)
    def port_desc_stats_reply_handler(self, ev):
        datapath = ev.msg.datapath
        dpid = datapath.id
        sw = self.get_switch_by_dpid(dpid)
        if sw is None:
            return

        # Build helpful mappings: name->port_no and hw_addr->port_no
        name_to_port = {}
        hwaddr_to_port = {}
        for p in ev.msg.body:
            try:
                pname = p.name.decode() if isinstance(p.name, bytes) else p.name
            except Exception:
                pname = str(p.name)
            name_to_port[pname] = p.port_no
            hwaddr_to_port[getattr(p, "hw_addr", "").lower()] = p.port_no

        neighbor_to_ofport = {}
        # For each configured interface, try name match first, then MAC match
        for iface in sw["interfaces"]:
            ifname = iface["name"]
            ifmac = iface.get("mac", "").lower()
            neighbor = iface["neighbor"]
            ofport = None
            if ifname in name_to_port:
                ofport = name_to_port[ifname]
            elif ifmac and ifmac in hwaddr_to_port:
                ofport = hwaddr_to_port[ifmac]
            else:
                # try partial match of name (some OVS names may include @ or container suffix)
                for pname, pno in name_to_port.items():
                    if ifname in pname:
                        ofport = pno
                        break

            if ofport is not None:
                neighbor_to_ofport[neighbor] = ofport
            else:
                self.logger.warning(f"[PortDesc] Could not map interface {ifname} (mac={ifmac}) on switch {sw['name']}")

        self.sw_ofport[sw["name"]] = neighbor_to_ofport
        self.logger.info(f"[PortDesc] Switch {sw['name']} port mapping: {neighbor_to_ofport}")

    def get_switch_by_dpid(self, dpid):
        for sw in self.switches:
            if sw["dpid"] == dpid:
                return sw
        return None

    def add_flow(self, datapath, priority, match, actions, idle_timeout=0, hard_timeout=0):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        inst = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS, actions)]
        mod = parser.OFPFlowMod(datapath=datapath, priority=priority, match=match,
                                instructions=inst, idle_timeout=idle_timeout, hard_timeout=hard_timeout)
        datapath.send_msg(mod)
        self.logger.debug(f"Flow added on DPID {datapath.id} - match={match} priority={priority}")

    def ip_in_subnet(self, ip, subnet):
        return ipaddress.IPv4Address(ip) in ipaddress.IPv4Network(subnet)

    def get_dst_interface(self, switch_name, dst_ip):
        intfs = self.sw_intf_ips.get(switch_name, {})
        for subnet, (ip, mac, ifname) in intfs.items():
            if self.ip_in_subnet(dst_ip, subnet):
                return (ip, mac, ifname)
        return None

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        msg = ev.msg
        datapath = msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        dpid = datapath.id
        sw = self.get_switch_by_dpid(dpid)
        if sw is None:
            self.logger.warning(f"PacketIn from unknown switch dpid {dpid}")
            return

        switch_name = sw["name"]

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        if eth is None:
            return

        # ignore LLDP
        if eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        # ARP handling
        arp_pkt = pkt.get_protocol(arp.arp)
        if arp_pkt:
            self.handle_arp(msg, datapath, eth, arp_pkt, switch_name)
            return

        ipv4_pkt = pkt.get_protocol(ipv4.ipv4)
        if not ipv4_pkt:
            # Not IPv4 — flood for now
            self.logger.debug(f"Non-IP on {switch_name}, flooding")
            self.flood_packet(msg, datapath)
            return

        src_ip = ipv4_pkt.src
        dst_ip = ipv4_pkt.dst
        ttl = ipv4_pkt.ttl

        if ttl is not None and ttl <= 1:
            self.logger.info(f"Drop: TTL<=1 {src_ip}->{dst_ip}")
            return

        dst_host = self.ip_to_host.get(dst_ip)
        if dst_host is None:
            self.logger.info(f"Unknown dst IP {dst_ip}, flooding")
            self.flood_packet(msg, datapath)
            return

        src_switch = switch_name
        dst_switch = dst_host["switch"]

        # If src_switch == dst_switch, we need to forward directly to host port
        if src_switch == dst_switch:
            # find host neighbor entry in sw_ofport
            out_port = self.sw_ofport.get(switch_name, {}).get(dst_host["name"])
            # find interface mac for outgoing iface on this switch
            out_if_mac = None
            for iface in sw["interfaces"]:
                if iface["neighbor"] == dst_host["name"]:
                    out_if_mac = iface["mac"]
                    break
            in_if_mac = dst_host["mac"]  # destination host MAC
            if out_port is None:
                self.logger.warning(f"No out_port to host {dst_host['name']} from {switch_name}, flooding")
                self.flood_packet(msg, datapath)
                return

            # create match and actions
            match = parser.OFPMatch(eth_type=ether_types.ETH_TYPE_IP, ipv4_dst=dst_ip)
            actions = [
                parser.OFPActionSetField(eth_dst=in_if_mac),
                parser.OFPActionSetField(eth_src=out_if_mac if out_if_mac else eth.src),
                parser.OFPActionDecNwTtl(),
                parser.OFPActionOutput(out_port)
            ]
            self.add_flow(datapath, 100, match, actions, idle_timeout=300, hard_timeout=600)

            out = parser.OFPPacketOut(datapath=datapath,
                                      buffer_id=ofproto.OFP_NO_BUFFER,
                                      in_port=msg.match.get("in_port", ofproto.OFPP_CONTROLLER),
                                      actions=actions,
                                      data=msg.data)
            datapath.send_msg(out)
            self.logger.debug(f"Forwarded to local host {dst_host['name']} on {switch_name} port {out_port}")
            return

        # compute shortest path between switches
        try:
            path = nx.shortest_path(self.net, src_switch, dst_switch, weight="weight")
            self.logger.debug(f"Path {src_switch}->{dst_switch}: {path}")
        except nx.NetworkXNoPath:
            self.logger.info(f"No path between {src_switch} and {dst_switch}")
            return

        if len(path) < 2:
            self.logger.info("Path too short, dropping")
            return

        next_hop = path[1]
        out_port = self.sw_ofport.get(switch_name, {}).get(next_hop)

        if out_port is None:
            self.logger.warning(f"No out_port from {switch_name} to next_hop {next_hop}, flooding")
            self.flood_packet(msg, datapath)
            return

        # find src interface MAC on this switch used to reach next_hop
        out_if_mac = None
        for iface in sw["interfaces"]:
            if iface["neighbor"] == next_hop:
                out_if_mac = iface["mac"]
                break

        # find neighbor switch and its interface MAC towards us (to set dst MAC on packet)
        in_if_mac = None
        neighbor_sw = None
        for s in self.switches:
            if s["name"] == next_hop:
                neighbor_sw = s
                break
        if neighbor_sw:
            for iface in neighbor_sw["interfaces"]:
                if iface["neighbor"] == switch_name:
                    in_if_mac = iface["mac"]
                    break

        # If next_hop is actually a host name (shouldn't be for inter-switch path, but handle)
        if next_hop in self.hostname_to_host:
            # next_hop is host
            in_if_mac = self.hostname_to_host[next_hop]["mac"]

        # Prepare match and actions (match on dst IP)
        match = parser.OFPMatch(
            eth_type=ether_types.ETH_TYPE_IP,
            ipv4_dst=dst_ip
        )

        actions = []
        if in_if_mac:
            actions.append(parser.OFPActionSetField(eth_dst=in_if_mac))
        else:
            # fallback: do not rewrite dst MAC
            self.logger.debug("No in_if_mac found, skipping eth_dst set")

        if out_if_mac:
            actions.append(parser.OFPActionSetField(eth_src=out_if_mac))
        else:
            self.logger.debug("No out_if_mac found, skipping eth_src set")

        actions.append(parser.OFPActionDecNwTtl())
        actions.append(parser.OFPActionOutput(out_port))

        # Install flow and send packet out
        self.add_flow(datapath, 100, match, actions, idle_timeout=300, hard_timeout=600)

        out = parser.OFPPacketOut(datapath=datapath,
                                  buffer_id=ofproto.OFP_NO_BUFFER,
                                  in_port=msg.match.get("in_port", ofproto.OFPP_CONTROLLER),
                                  actions=actions,
                                  data=msg.data)
        datapath.send_msg(out)
        self.logger.debug(f"PacketOut from {switch_name} to next_hop {next_hop} port {out_port}")

    def handle_arp(self, msg, datapath, eth, arp_pkt, switch_name):
        parser = datapath.ofproto_parser
        ofproto = datapath.ofproto

        self.logger.debug(f"ARP op={arp_pkt.opcode} from {arp_pkt.src_ip} -> {arp_pkt.dst_ip} on {switch_name}")

        # ARP request: if dst is one of the switch's interface IPs (proxy ARP), reply
        if arp_pkt.opcode == arp.ARP_REQUEST:
            intfs = self.sw_intf_ips.get(switch_name, {})
            for subnet, (ip, mac, ifname) in intfs.items():
                if arp_pkt.dst_ip == ip:
                    self.send_arp_reply(datapath, eth, arp_pkt, mac, msg.match.get("in_port", ofproto.OFPP_FLOOD))
                    self.logger.info(f"Proxy ARP reply from {switch_name} for {arp_pkt.dst_ip}")
                    return
            # unknown ARP target: flood so that real host answers
            self.logger.debug(f"ARP request for unknown {arp_pkt.dst_ip} on {switch_name}, flooding")
            self.flood_packet(msg, datapath)
        elif arp_pkt.opcode == arp.ARP_REPLY:
            # Let normal processing handle ARP replies; simply flood to ensure host gets it
            self.flood_packet(msg, datapath)

    def send_arp_reply(self, datapath, eth, arp_pkt, target_mac, in_port):
        parser = datapath.ofproto_parser
        ofproto = datapath.ofproto

        # Build Ethernet + ARP reply
        ether_reply = ethernet.ethernet(dst=eth.src, src=target_mac, ethertype=ether_types.ETH_TYPE_ARP)
        # arp.arp(opcode, src_mac, src_ip, dst_mac, dst_ip)
        arp_reply = arp.arp(opcode=arp.ARP_REPLY,
                            src_mac=target_mac,
                            src_ip=arp_pkt.dst_ip,
                            dst_mac=arp_pkt.src_mac,
                            dst_ip=arp_pkt.src_ip)
        pkt = packet.Packet()
        pkt.add_protocol(ether_reply)
        pkt.add_protocol(arp_reply)
        pkt.serialize()

        actions = [parser.OFPActionOutput(in_port)]
        out = parser.OFPPacketOut(datapath=datapath, buffer_id=ofproto.OFP_NO_BUFFER,
                                  in_port=ofproto.OFPP_CONTROLLER, actions=actions, data=pkt.data)
        datapath.send_msg(out)
        self.logger.debug(f"Sent ARP reply to {arp_pkt.src_ip} for {arp_pkt.dst_ip}")

    def flood_packet(self, msg, datapath):
        # basic flood with small rate-limit to reduce log noise
        self.flood_count += 1
        if self.flood_count > 200:
            return
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        actions = [parser.OFPActionOutput(ofproto.OFPP_FLOOD)]

        out = parser.OFPPacketOut(datapath=datapath, buffer_id=msg.buffer_id,
                                  in_port=msg.match.get('in_port', ofproto.OFPP_CONTROLLER), actions=actions, data=msg.data)
        datapath.send_msg(out)
        self.logger.debug("Flooded packet")
