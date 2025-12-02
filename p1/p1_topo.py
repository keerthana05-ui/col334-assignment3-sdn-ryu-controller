import os
from mininet.topo import Topo
from mininet.net import Mininet
from mininet.log import setLogLevel, info
from mininet.cli import CLI
from mininet.node import RemoteController, OVSSwitch
from mininet.link import TCLink

OF_PORT = int(os.environ.get("OF_PORT", "6653"))

class RingTopo(Topo):
    def build(self, n=4):
        switches = [self.addSwitch(f's{i+1}') for i in range(n)]
        hosts = [self.addHost(f'h{i+1}', ip=f'10.0.0.{i+1}/24') for i in range(n)]

        # Attach hosts to switches
        for i in range(n):
            self.addLink(hosts[i], switches[i])

        # Connect ring
        for i in range(n):
            self.addLink(switches[i], switches[(i+1) % n])

topos = {'topo': RingTopo}

def run():
    topo = RingTopo()
    net = Mininet(topo=topo, switch=OVSSwitch, build=False, controller=None,
                  autoSetMacs=True, autoStaticArp=False, link=TCLink)
    net.addController('c0', controller=RemoteController, ip='127.0.0.1',
                      protocol='tcp', port=OF_PORT)
    net.build()
    net.start()
    CLI(net)
    net.stop()

if __name__ == '__main__':
    setLogLevel('info'); run()