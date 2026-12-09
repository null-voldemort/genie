#!/usr/bin/env python3
import time
import uuid
import requests
import threading
import os
import random
import json
import sys
from lxml import etree
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from rich.prompt import Prompt

# ==========================================
# 1. CONFIGURATION
# ==========================================
ACS_URL      = "http://edcusers.com:7547"
ACS_USERNAME = "SD-133"
ACS_PASSWORD = "DM?996WrY"

PERIODIC_INFORM_INTERVAL = 30
RETRY_INTERVAL           = 10
REQUEST_TIMEOUT          = 10
CONFIG_FILE              = "routers.json"

# ==========================================
# 2. GLOBAL STATE & LOCKS
# ==========================================
ACTIVE_ROUTERS = {} 
LOG_MESSAGES = []
CLOUDFLARE_URL = ""
CONSOLE = Console()

LOG_LOCK = threading.Lock()
ROUTER_LOCK = threading.Lock()

# IP POOL
ALL_SUBNETS = []

def load_ip_pools():
    global ALL_SUBNETS
    try:
        with open("wan.txt", "r") as f: wans = f.read().splitlines()
        with open("ip.txt", "r") as f: ips = f.read().splitlines()
        
        for w, i in zip(wans, ips):
            if w.strip() and i.strip():
                wan_prefix = ".".join(w.strip().split(".")[:3])
                lan_prefix = ".".join(i.strip().split(".")[:3])
                ALL_SUBNETS.append((wan_prefix, lan_prefix))
    except Exception as e:
        print(f"[!] Warning: Could not load wan.txt/ip.txt. {e}")

def log(msg, style="white"):
    timestamp = datetime.now().strftime("%H:%M:%S")
    with LOG_LOCK:
        LOG_MESSAGES.append(f"[{style}][{timestamp}] {msg}[/{style}]")
        if len(LOG_MESSAGES) > 10: 
            LOG_MESSAGES.pop(0)

# ==========================================
# 3. KEYBOARD INPUT LISTENER (MOUSE PROOF)
# ==========================================
def get_char():
    if os.name == 'nt':
        import msvcrt
        if msvcrt.kbhit():
            raw = msvcrt.getch()
            if raw in (b'\x00', b'\xe0'):
                if msvcrt.kbhit(): msvcrt.getch()
                return None
            if raw == b'\x1b':
                while msvcrt.kbhit(): msvcrt.getch()
                return None
            try:
                char = raw.decode('utf-8')
                if char.isprintable() or char in ('\r', '\x08', '\x03'):
                    return char
                return None
            except: return None
        return None
    else:
        import select, termios, tty
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            if select.select([sys.stdin], [], [], 0)[0]: return sys.stdin.read(1)
            return None
        finally: termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

# ==========================================
# 4. SAVE / LOAD CONFIGURATION
# ==========================================
def load_saved_routers():
    if not os.path.exists(CONFIG_FILE): return []
    try:
        with open(CONFIG_FILE, "r") as f: return json.load(f)
    except: return []

def save_routers():
    with ROUTER_LOCK:
        data = [{
            "name": r.name, 
            "mac": r.mac, 
            "user": r.user,
            "wan_ip": r.wan_ip,
            "lan_ip": r.lan_ip,
            "base_uptime": r.base_uptime,
            "base_dl": r.base_dl,
            "base_ul": r.base_ul
        } for r in ACTIVE_ROUTERS.values()]
        with open(CONFIG_FILE, "w") as f: json.dump(data, f, indent=4)

# ==========================================
# 5. CWMP ROUTER CLASS
# ==========================================
class RouterSimulator(threading.Thread):
    def __init__(self, name, mac, user, wan_ip, lan_ip, base_uptime=None, base_dl=None, base_ul=None):
        super().__init__()
        self.name = name
        self.mac = mac.upper().replace("-", ":")
        self.user = user
        self.wan_ip = wan_ip
        self.lan_ip = lan_ip
        self.ssid = name
        
        # UPTIME: Between 30 mins (1800s) and 24 hours (86400s)
        self.base_uptime = base_uptime if base_uptime is not None else random.randint(1800, 86400)
        
        # DATA USAGE BASE: Download between 500MB and 3.5GB, Upload between 100MB and 1GB
        # (Kept under 4GB to prevent TR-069 xsd:unsignedInt overflow)
        self.base_dl = base_dl if base_dl is not None else random.randint(500 * 1024**2, 3500 * 1024**2)
        self.base_ul = base_ul if base_ul is not None else random.randint(100 * 1024**2, 1000 * 1024**2)
        
        # RATES
        self.dl_rate = random.randint(100 * 1024, 2000 * 1024)
        self.ul_rate = random.randint(50 * 1024, 500 * 1024)
        
        self.thread_start_time = time.time()
        
        self.oui = self.mac.replace(":", "")[:6]
        self.serial = self.mac.replace(":", "")
        self.manufacturer = "H3C"
        self.product_class = "NX30-EU"
        
        # Generate 4 to 8 connected users
        self.connected_users = []
        phones = [
            "Infinix Hot 9 Play", "Tecno Camon CN5", "Realme C15", "Vivo Y11", 
            "Redmi 9A", "Oppo A15", "Samsung A12", "Realme 7i", "Walton Primo",
            "iPhone 11", "iPhone 13 Pro", "Xiaomi Poco M3", "OnePlus Nord", 
            "Symphony Z33", "Nokia G20", "Motorola G30"
        ]
        num_users = random.randint(4, 8)
        lan_prefix = ".".join(lan_ip.split(".")[:3])
        
        for i in range(1, num_users + 1):
            self.connected_users.append({
                "hostname": f"{random.choice(phones)}-{random.randint(10,99)}",
                "mac": f"00:1A:7D:{random.randint(10,99):02X}:{random.randint(10,99):02X}:{random.randint(10,99):02X}",
                "ip": f"{lan_prefix}.{random.randint(10, 254)}"
            })

        self.status = "Starting"
        self.daemon = True
        self.session = requests.Session()
        self.session.auth = (ACS_USERNAME, ACS_PASSWORD)

    def get_current_uptime(self):
        return self.base_uptime + int(time.time() - self.thread_start_time)

    def run(self):
        log(f"[{self.name}] Booting up... (Uptime: {self.get_current_uptime()}s)", "cyan")
        self.status = "Connecting"
        
        time.sleep(random.uniform(0.5, 3.0))
        
        connected = False
        while not connected:
            connected = self.send_inform("0 BOOTSTRAP")
            if not connected:
                self.status = "Retrying"
                time.sleep(RETRY_INTERVAL)

        self.status = "Online"
        
        while True:
            sleep_time = PERIODIC_INFORM_INTERVAL + random.randint(1, 15)
            for _ in range(sleep_time):
                time.sleep(1)
            self.send_inform("4 VALUE CHANGE") 

    def send_inform(self, event_code="4 VALUE CHANGE"):
        params = self.build_parameters()
        
        param_xml = ""
        for k, v in params.items():
            # FIX: Send the correct TR-069 data types for the XML
            if any(x in k for x in ["Bytes", "Packets", "UpTime", "Uptime", "NumberOfEntries"]):
                param_xml += f'<ParameterValueStruct><Name>{k}</Name><Value xsi:type="xsd:unsignedInt">{v}</Value></ParameterValueStruct>'
            else:
                param_xml += f'<ParameterValueStruct><Name>{k}</Name><Value xsi:type="xsd:string">{v}</Value></ParameterValueStruct>'

        body = (
            '<cwmp:Inform>'
            '<DeviceId>'
            f'<Manufacturer>{self.manufacturer}</Manufacturer>'
            f'<OUI>{self.oui}</OUI>'
            f'<ProductClass>{self.product_class}</ProductClass>'
            f'<SerialNumber>{self.serial}</SerialNumber>'
            '</DeviceId>'
            '<Event>'
            f'<EventStruct><EventCode>{event_code}</EventCode><CommandKey></CommandKey></EventStruct>'
            '</Event>'
            '<MaxEnvelopes>1</MaxEnvelopes>'
            f'<CurrentTime>{datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}</CurrentTime>'
            '<RetryCount>0</RetryCount>'
            f'<ParameterList>{param_xml}</ParameterList>'
            '</cwmp:Inform>'
        )

        xml = self.envelope(f"inform-{uuid.uuid4().hex[:8]}", body)
        try:
            r = self.session.post(ACS_URL, data=xml, headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": '""', "Connection": "close"}, timeout=REQUEST_TIMEOUT)
            
            status_style = "green" if r.status_code == 200 else "red"
            log(f"[{self.name}] INFORM ({event_code}) → HTTP {r.status_code}", status_style)
            
            if r.status_code == 200:
                if r.text.strip():
                    self.process_acs_requests(r.text)
                else:
                    self.close_session()
                return True
            return False
        except Exception as e:
            log(f"[{self.name}] INFORM failed: {e}", "red")
            return False

    def process_acs_requests(self, xml_text):
        try:
            root = etree.fromstring(xml_text.encode())
            id_el = root.find(".//{urn:dslforum-org:cwmp-1-0}ID")
            cwmp_id = id_el.text if id_el is not None else f"rsp-{uuid.uuid4().hex[:8]}"
        except: return

        handled = False
        for el in root.iter():
            local = etree.QName(el).localname
            if local in ("GetParameterValues", "SetParameterValues", "GetParameterNames", "Reboot"):
                handled = True
                log(f"[{self.name}] ACS CMD: {local}", "yellow")
                
                if local == "GetParameterValues":
                    names = [n.text for n in el.iter() if etree.QName(n).localname == "string"]
                    params = self.build_parameters()
                    out = []
                    for n in names:
                        if n in params:
                            out.append(f'<ParameterValueStruct><Name>{n}</Name><Value xsi:type="xsd:string">{params[n]}</Value></ParameterValueStruct>')
                    self.send_response(cwmp_id, "GetParameterValues", f"<ParameterList>{''.join(out)}</ParameterList>")
                
                elif local == "GetParameterNames":
                    out = []
                    for k in self.build_parameters().keys():
                        out.append(f'<ParameterInfoStruct><Name>{k}</Name><Writable>1</Writable></ParameterInfoStruct>')
                    self.send_response(cwmp_id, "GetParameterNames", f"<ParameterList>{''.join(out)}</ParameterList>")
                
                elif local == "SetParameterValues":
                    self.send_response(cwmp_id, "SetParameterValues", "<Status><ParameterList/></Status>")
                elif local == "Reboot":
                    self.send_response(cwmp_id, "Reboot", "<RebootResponse/>")

        if not handled:
            self.close_session()

    def send_response(self, cwmp_id, rpc, inner):
        body = f'<cwmp:{rpc}Response>{inner}</cwmp:{rpc}Response>'
        xml = self.envelope(cwmp_id, body)
        try:
            r = self.session.post(ACS_URL, data=xml, headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": '""', "Connection": "close"}, timeout=REQUEST_TIMEOUT)
            
            status_style = "green" if r.status_code == 200 else "red"
            log(f"[{self.name}] Sent {rpc} → HTTP {r.status_code}", status_style)
            
            if r.text.strip() and r.status_code == 200:
                self.process_acs_requests(r.text)
            else:
                self.close_session()
        except: pass

    def close_session(self):
        try: self.session.post(ACS_URL, data=b"", headers={"Connection": "close"}, timeout=5)
        except: pass

    def envelope(self, cwmp_id, body):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<soap-env:Envelope xmlns:soap-env="http://schemas.xmlsoap.org/soap/envelope/" xmlns:soap-enc="http://schemas.xmlsoap.org/soap/encoding/" xmlns:cwmp="urn:dslforum-org:cwmp-1-0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema">'
            f'<soap-env:Header><cwmp:ID soap-env:mustUnderstand="1">{cwmp_id}</cwmp:ID></soap-env:Header>'
            f'<soap-env:Body>{body}</soap-env:Body>'
            '</soap-env:Envelope>'
        )
        return xml.encode("utf-8")

    def build_parameters(self):
        # Calculate dynamic values
        elapsed = time.time() - self.thread_start_time
        current_uptime = self.base_uptime + int(elapsed)
        
        # Keep under 4GB max to prevent 32-bit unsigned int overflow
        current_dl = min(self.base_dl + int(elapsed * self.dl_rate), 4294000000)
        current_ul = min(self.base_ul + int(elapsed * self.ul_rate), 4294000000)
        
        current_pkts_dl = current_dl // 1000
        current_pkts_ul = current_ul // 1000

        p = {
            "InternetGatewayDevice.DeviceInfo.Manufacturer": self.manufacturer,
            "InternetGatewayDevice.DeviceInfo.ManufacturerOUI": self.oui,
            "InternetGatewayDevice.DeviceInfo.ProductClass": self.product_class,
            "InternetGatewayDevice.DeviceInfo.ModelName": self.product_class,
            "InternetGatewayDevice.DeviceInfo.SerialNumber": self.serial,
            "InternetGatewayDevice.DeviceInfo.HardwareVersion": "V1.0",
            "InternetGatewayDevice.DeviceInfo.SoftwareVersion": "V100R007",
            
            # DYNAMIC UPTIME
            "InternetGatewayDevice.DeviceInfo.UpTime": str(current_uptime),
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.Uptime": str(current_uptime),
            "InternetGatewayDevice.WANDevice.1.WANCommonInterfaceConfig.Uptime": str(current_uptime),
            
            # DYNAMIC DATA USAGE (WAN Common)
            "InternetGatewayDevice.WANDevice.1.WANCommonInterfaceConfig.TotalBytesReceived": str(current_dl),
            "InternetGatewayDevice.WANDevice.1.WANCommonInterfaceConfig.TotalBytesSent": str(current_ul),
            "InternetGatewayDevice.WANDevice.1.WANCommonInterfaceConfig.TotalPacketsReceived": str(current_pkts_dl),
            "InternetGatewayDevice.WANDevice.1.WANCommonInterfaceConfig.TotalPacketsSent": str(current_pkts_ul),
            
            # DYNAMIC DATA USAGE (WAN IP Connection Stats)
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.Stats.EthernetBytesReceived": str(current_dl),
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.Stats.EthernetBytesSent": str(current_ul),
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.Stats.EthernetPacketsReceived": str(current_pkts_dl),
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.Stats.EthernetPacketsSent": str(current_pkts_ul),
            
            # DYNAMIC DATA USAGE (LAN Ethernet Stats)
            "InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.1.Stats.BytesReceived": str(current_dl),
            "InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.1.Stats.BytesSent": str(current_ul),
            "InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.1.Stats.PacketsReceived": str(current_pkts_dl),
            "InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.1.Stats.PacketsSent": str(current_pkts_ul),

            "InternetGatewayDevice.LANDevice.1.WLANConfiguration.1.SSID": self.ssid,
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANPPPConnection.1.Username": self.user,
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.Username": self.user,
            "InternetGatewayDevice.ManagementServer.ConnectionRequestUsername": self.user,
            "InternetGatewayDevice.UserInterface.X_HUAWEI_Web.UserInfo.1.Username": self.user,
            "InternetGatewayDevice.DeviceInfo.Description": self.user,
            "InternetGatewayDevice.DeviceInfo.FriendlyName": self.user,
            
            "InternetGatewayDevice.ManagementServer.Username": ACS_USERNAME,
            "InternetGatewayDevice.ManagementServer.Password": ACS_PASSWORD,
            "InternetGatewayDevice.ManagementServer.URL": ACS_URL,
            "InternetGatewayDevice.ManagementServer.ConnectionRequestURL": f"{CLOUDFLARE_URL}/connreq?mac={self.mac}",
            "InternetGatewayDevice.ManagementServer.PeriodicInformInterval": str(PERIODIC_INFORM_INTERVAL),
            
            "InternetGatewayDevice.LANDevice.1.LANHostConfigManagement.IPInterface.1.IPInterfaceIPAddress": self.lan_ip,
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.ExternalIPAddress": self.wan_ip,
            
            "InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.MACAddress": self.mac,
            "InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.1.MACAddress": self.mac,
            "InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig.1.Status": "Up",
            
            "InternetGatewayDevice.LANDevice.1.Hosts.HostNumberOfEntries": str(len(self.connected_users))
        }
        
        for i, user in enumerate(self.connected_users, start=1):
            base_host = f"InternetGatewayDevice.LANDevice.1.Hosts.Host.{i}."
            p[base_host + "HostName"] = user["hostname"]
            p[base_host + "IPAddress"] = user["ip"]
            p[base_host + "MACAddress"] = user["mac"]
            p[base_host + "Active"] = "true"
            p[base_host + "Layer2Interface"] = "InternetGatewayDevice.LANDevice.1.WLANConfiguration.1"
            
        return p

# ==========================================
# 6. CONNECTION REQUEST LISTENER
# ==========================================
class ConnReqHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        mac = query.get("mac", [None])[0]
        
        if mac:
            mac = mac.upper()
            if mac in ACTIVE_ROUTERS:
                log(f"[{mac}] CONNECTION REQUEST from ACS!", "magenta")
                threading.Thread(target=ACTIVE_ROUTERS[mac].send_inform, args=("1 BOOT",)).start()
            else:
                log(f"[!] Unknown ConnReq for {mac}", "red")
            
    def log_message(self, format, *args): pass

def start_http_server():
    server = HTTPServer(('0.0.0.0', 7547), ConnReqHandler)
    server.serve_forever()

# ==========================================
# 7. LIVE DASHBOARD UI
# ==========================================
def make_layout():
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="routers", ratio=1), 
        Layout(name="logs", size=10),   
        Layout(name="input", size=3)
    )
    return layout

def generate_ui(layout, user_input):
    layout["header"].update(Panel(Text(f"EDC CWMP MULTI-ROUTER SIMULATOR | Tunnel: {CLOUDFLARE_URL}", justify="center", style="bold white on blue")))
    
    table = Table(expand=True, border_style="cyan")
    table.add_column("Name / SSID", style="cyan")
    table.add_column("MAC Address", style="magenta")
    table.add_column("WAN IP", style="green")
    table.add_column("LAN IP", style="green")
    table.add_column("Uptime", style="blue")
    table.add_column("Users", style="yellow")
    table.add_column("Status", style="yellow")

    with ROUTER_LOCK:
        for mac, r in ACTIVE_ROUTERS.items():
            status_style = "bold green" if r.status == "Online" else "bold red"
            upt = r.get_current_uptime()
            hours = upt // 3600
            minutes = (upt % 3600) // 60
            table.add_row(r.name, r.mac, r.wan_ip, r.lan_ip, f"{hours}h {minutes}m", str(len(r.connected_users)), f"[{status_style}]{r.status}[/]")
    
    layout["routers"].update(Panel(table, title="Active Routers"))
    
    with LOG_LOCK:
        log_text = "\n".join(LOG_MESSAGES) if LOG_MESSAGES else "Waiting for events..."
    layout["logs"].update(Panel(log_text, title="Live Logs (Real-time)"))
    
    layout["input"].update(Panel(Text(f"> {user_input}", style="bold green"), title="Command (type 'add', 'delete', or 'exit' and press Enter)"))

# ==========================================
# 8. MAIN
# ==========================================
def main():
    global CLOUDFLARE_URL
    os.system('cls' if os.name == 'nt' else 'clear')
    CONSOLE.print(Panel.fit("[bold cyan]EDC CWMP MULTI-ROUTER TOOLKIT[/bold cyan]", border_style="cyan"))
    
    load_ip_pools()
    log(f"Loaded {len(ALL_SUBNETS)} available subnets from text files.", "green")

    CLOUDFLARE_URL = Prompt.ask("Enter your Cloudflare Tunnel URL").strip()
    if not CLOUDFLARE_URL.startswith("http"):
        CLOUDFLARE_URL = "https://" + CLOUDFLARE_URL
    CLOUDFLARE_URL = CLOUDFLARE_URL.rstrip("/")
    
    threading.Thread(target=start_http_server, daemon=True).start()

    saved_routers = load_saved_routers()
    if saved_routers:
        used_lan_prefixes = { ".".join(r['lan_ip'].split(".")[:3]) for r in saved_routers if 'lan_ip' in r }
        
        for r in saved_routers:
            wan_ip = r.get('wan_ip')
            lan_ip = r.get('lan_ip')
            
            # Reload base values or generate new ones if missing
            base_uptime = r.get('base_uptime', random.randint(1800, 86400))
            base_dl = r.get('base_dl', random.randint(500 * 1024**2, 3500 * 1024**2))
            base_ul = r.get('base_ul', random.randint(100 * 1024**2, 1000 * 1024**2))
            
            if not wan_ip or not lan_ip:
                available = [p for p in ALL_SUBNETS if p[1] not in used_lan_prefixes]
                if available:
                    wan_prefix, lan_prefix = available[0]
                    wan_ip = f"{wan_prefix}.{random.randint(2, 254)}"
                    lan_ip = f"{lan_prefix}.1"
                    used_lan_prefixes.add(lan_prefix)
                else:
                    log(f"Cannot load router {r['name']}: No IPs left", "red")
                    continue

            router = RouterSimulator(r['name'], r['mac'], r.get('user', r['name']), wan_ip, lan_ip, base_uptime, base_dl, base_ul)
            ACTIVE_ROUTERS[router.mac] = router
            router.start()
            
        save_routers() 
        log(f"Loaded {len(ACTIVE_ROUTERS)} routers from {CONFIG_FILE}", "cyan")

    layout = make_layout()
    user_input = ""

    with Live(layout, refresh_per_second=10, screen=True) as live:
        while True:
            generate_ui(layout, user_input)
            live.update(layout)

            char = get_char()
            if char:
                if char == '\r': 
                    cmd = user_input.strip().lower()
                    user_input = ""
                    
                    if cmd == 'exit':
                        break
                        
                    elif cmd == 'add':
                        used_lan_prefixes = { ".".join(r.lan_ip.split(".")[:3]) for r in ACTIVE_ROUTERS.values() }
                        available = [p for p in ALL_SUBNETS if p[1] not in used_lan_prefixes]
                        
                        if not available:
                            log("No available IPs left in the pool!", "red")
                            time.sleep(2)
                            continue

                        live.stop()
                        print("\n--- ADD ROUTER ---")
                        name = Prompt.ask("School Name / SSID")
                        mac = Prompt.ask("MAC Address").strip().upper().replace("-", ":")
                        user = Prompt.ask("Custom Username (leave blank for default)")
                        
                        if len(mac) != 17:
                            print("[!] Invalid MAC format.")
                            time.sleep(2)
                        else:
                            if not user: user = name
                            
                            wan_prefix, lan_prefix = available[0]
                            wan_ip = f"{wan_prefix}.{random.randint(2, 254)}"
                            lan_ip = f"{lan_prefix}.1"
                            
                            router = RouterSimulator(name, mac, user, wan_ip, lan_ip)
                            with ROUTER_LOCK:
                                ACTIVE_ROUTERS[router.mac] = router
                            router.start()
                            save_routers()
                        live.start()
                        
                    elif cmd == 'delete':
                        live.stop()
                        print("\n--- DELETE ROUTER ---")
                        mac = Prompt.ask("Enter MAC Address to delete").strip().upper().replace("-", ":")
                        if mac in ACTIVE_ROUTERS:
                            with ROUTER_LOCK:
                                del ACTIVE_ROUTERS[mac]
                            save_routers()
                            print(f"[+] Deleted {mac}. IPs returned to pool.")
                            time.sleep(1)
                        else:
                            print("[-] MAC not found.")
                            time.sleep(2)
                        live.start()

                elif char == '\x08': 
                    user_input = user_input[:-1]
                elif char == '\x03': 
                    break
                elif char.isprintable():
                    user_input += char

            time.sleep(0.05)

if __name__ == "__main__":
    try: main()
    except KeyboardInterrupt: pass