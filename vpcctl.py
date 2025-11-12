#!/usr/bin/env python3

import subprocess
import argparse
import sys
import os

# --- Helper Function ---
def run_cmd(command):
    """Helper function to run a shell command and print it."""
    print(f"Executing: {command}")
    try:
        subprocess.run(command, shell=True, check=True)
    except subprocess.CalledProcessError as e:
        print(f"Error executing command: {e}")
        sys.exit(1)

# --- Utility Functions ---
def get_ip_info(bridge_name):
    """Retrieves the full IP/CIDR and Gateway IP from a running bridge."""
    try:
        ip_info_out = subprocess.check_output(
            f"ip -4 addr show {bridge_name} | grep -oP 'inet \\K[0-9./]+'", shell=True
        ).decode().strip()

        if not ip_info_out:
            return None, None

        vpc_gateway_ip_full = ip_info_out
        vpc_gateway_ip = vpc_gateway_ip_full.split('/')[0]

        vpc_cidr_out = subprocess.check_output(
            f"ip route show dev {bridge_name} | grep -oP '[0-9./]+'", shell=True
        ).decode().split()[0].strip()

        return vpc_gateway_ip, vpc_cidr_out

    except subprocess.CalledProcessError:
        return None, None

# --- Part 1 Logic Functions ---
def create_vpc(vpc_name, vpc_cidr):
    """Creates the VPC (a Linux Bridge)."""
    print(f"--- Creating VPC {vpc_name} ---")
    bridge_name = f"br-{vpc_name}"

    ip_base = vpc_cidr.split('/')[0].rsplit('.', 1)[0]
    prefix = vpc_cidr.split('/')[1]
    gateway_ip = f"{ip_base}.1/{prefix}"

    run_cmd(f"sudo ip link add name {bridge_name} type bridge")
    run_cmd(f"sudo ip addr add {gateway_ip} dev {bridge_name}")
    run_cmd(f"sudo ip link set dev {bridge_name} up")

    print(f"✅ VPC {vpc_name} created with bridge {bridge_name} and gateway {gateway_ip}")

def create_subnet(vpc_name, subnet_name, subnet_cidr):
    """Creates a Subnet (a Network Namespace) and connects it."""
    print(f"--- Creating Subnet {subnet_name} in VPC {vpc_name} ---")

    bridge_name = f"br-{vpc_name}"
    ns_name = f"ns-{vpc_name}-{subnet_name}"
    veth_ns = f"veth-{subnet_name}-ns"
    veth_br = f"veth-{subnet_name}-br"

    vpc_gateway_ip, vpc_cidr_out = get_ip_info(bridge_name)
    if not vpc_gateway_ip:
        print(f"Error: VPC {vpc_name} bridge ({bridge_name}) does not exist or has no IP.")
        return

    ip_base = subnet_cidr.split('/')[0].rsplit('.', 1)[0]
    prefix = subnet_cidr.split('/')[1]
    interface_ip = f"{ip_base}.10/{prefix}"

    # 1-7: Create NS, Veth, assign IP, bring up interfaces
    run_cmd(f"sudo ip netns add {ns_name}")
    run_cmd(f"sudo ip link add {veth_ns} type veth peer name {veth_br}")
    run_cmd(f"sudo ip link set {veth_ns} netns {ns_name}")
    run_cmd(f"sudo ip link set {veth_br} master {bridge_name}")
    run_cmd(f"sudo ip netns exec {ns_name} ip link set dev lo up")
    run_cmd(f"sudo ip netns exec {ns_name} ip addr add {interface_ip} dev {veth_ns}")
    run_cmd(f"sudo ip netns exec {ns_name} ip link set dev {veth_ns} up")

    # 8. FIX: Add the specific on-link route.
    run_cmd(f"sudo ip netns exec {ns_name} ip route add {vpc_cidr_out} dev {veth_ns}")

    # 9. Add the default route *inside* the namespace
    run_cmd(f"sudo ip netns exec {ns_name} ip route add default via {vpc_gateway_ip}")

    # 10. Configure *outside* the namespace
    run_cmd(f"sudo ip link set dev {veth_br} up")

    print(f"✅ Subnet {subnet_name} created in {ns_name} and attached to {bridge_name}")

def delete_vpc(vpc_name):
    """Deletes a VPC and all its subnets."""
    print(f"--- Deleting VPC {vpc_name} ---")

    bridge_name = f"br-{vpc_name}"

    try:
        ns_list_out = subprocess.check_output(f"sudo ip netns list | grep 'ns-{vpc_name}-' | awk '{{print $1}}'", shell=True).decode().strip()
        namespaces = ns_list_out.split('\n') if ns_list_out else []

        for ns in namespaces:
            if ns:
                print(f"Deleting subnet namespace: {ns}")
                run_cmd(f"sudo ip netns delete {ns}")
    except subprocess.CalledProcessError:
        print("No subnets found to delete or cleanup command failed.")

    # 2. Bring the bridge down and delete
    try:
        run_cmd(f"sudo ip link set dev {bridge_name} down")
        run_cmd(f"sudo ip link del dev {bridge_name}")
    except subprocess.CalledProcessError as e:
        if "No such device" not in str(e):
             print(f"Error during bridge deletion: {e}")

    print(f"✅ VPC {vpc_name} and all associated resources deleted.")

# --- Part 2 Logic Functions (NAT) ---
def enable_nat(subnet_cidr, host_interface):
    """Enables outbound internet access (NAT) for a given subnet CIDR."""
    print(f"--- Enabling NAT for {subnet_cidr} via {host_interface} ---")

    # 1. MASQUERADE (NAT) Rule: Change source IP to host's public IP
    run_cmd(f"sudo iptables -t nat -A POSTROUTING -s {subnet_cidr} -o {host_interface} -j MASQUERADE")

    # 2. FORWARD Chain Rules: Allow traffic from the subnet to be forwarded
    run_cmd(f"sudo iptables -A FORWARD -s {subnet_cidr} -o {host_interface} -j ACCEPT")
    run_cmd(f"sudo iptables -A FORWARD -i {host_interface} -d {subnet_cidr} -m state --state RELATED,ESTABLISHED -j ACCEPT")

    print(f"✅ NAT enabled for {subnet_cidr}. Subnet is now public.")

def disable_nat(subnet_cidr, host_interface):
    """Removes the NAT rules from the host's iptables."""
    print(f"--- Disabling NAT for {subnet_cidr} ---")

    # Delete rules (must match exactly)
    run_cmd(f"sudo iptables -t nat -D POSTROUTING -s {subnet_cidr} -o {host_interface} -j MASQUERADE")
    run_cmd(f"sudo iptables -D FORWARD -s {subnet_cidr} -o {host_interface} -j ACCEPT")
    run_cmd(f"sudo iptables -D FORWARD -i {host_interface} -d {subnet_cidr} -m state --state RELATED,ESTABLISHED -j ACCEPT")

    print(f"✅ NAT disabled. Subnet is now internal-only.")


# --- Part 3A Logic Functions (Isolation/Firewall) ---
def set_subnet_firewall(vpc_name, subnet_name, action, protocol="icmp"):
    """
    Implements a basic firewall inside the network namespace (NACL) to block traffic.
    """
    print(f"--- Applying Firewall to Subnet {subnet_name} in {vpc_name} ---")

    ns_name = f"ns-{vpc_name}-{subnet_name}"

    if action.upper() == "BLOCK":
        # Block a specific protocol (e.g., ICMP/ping)
        rule = f"-A INPUT -p {protocol} -j DROP"
        run_cmd(f"sudo ip netns exec {ns_name} iptables {rule}")
        print(f"⚠️ Rule Added: BLOCK {protocol} traffic to {ns_name}.")

    elif action.upper() == "ALLOW_ALL":
        # Reset firewall rules to default ACCEPT policy (flush + set policy)
        run_cmd(f"sudo ip netns exec {ns_name} iptables -F")
        run_cmd(f"sudo ip netns exec {ns_name} iptables -P INPUT ACCEPT")
        print("✅ Firewall flushed and reset to default ALLOW_ALL policy.")

    else:
        print("Error: Action must be 'BLOCK' or 'ALLOW_ALL'.")
        sys.exit(1)


# --- Part 3B Logic Functions (Peering) ---
def peer_vpcs(vpc1_name, vpc2_name, vpc1_cidr, vpc2_cidr):
    """Peers two VPCs using a Veth link and static routing."""
    print(f"--- Establishing Peering Link between {vpc1_name} and {vpc2_name} ---")

    br1 = f"br-{vpc1_name}"
    br2 = f"br-{vpc2_name}"

    # Peering link names
    peerveth1 = f"pv-{vpc1_name}"
    peerveth2 = f"pv-{vpc2_name}"

    # Peering IPs (Must be outside the VPC CIDRs and dedicated, /30 range)
    peering_ip1 = "192.168.10.1/30"
    peering_ip2 = "192.168.10.2/30"

    # 1. Create the Veth pair
    run_cmd(f"sudo ip link add {peerveth1} type veth peer name {peerveth2}")

    # 2. Attach Veth ends to respective bridges
    run_cmd(f"sudo ip link set {peerveth1} master {br1}")
    run_cmd(f"sudo ip link set {peerveth2} master {br2}")

    # 3. Assign IPs to the Veth ends (The peering interface IPs)
    run_cmd(f"sudo ip addr add {peering_ip1} dev {peerveth1}")
    run_cmd(f"sudo ip addr add {peering_ip2} dev {peerveth2}")

    # 4. Bring up the peering interfaces
    run_cmd(f"sudo ip link set dev {peerveth1} up")
    run_cmd(f"sudo ip link set dev {peerveth2} up")

    # 5. Add Static Route to VPC1 Bridge (Route to VPC2 CIDR via peering IP2)
    # FIX: Remove 'dev {br1}' to avoid 'invalid gateway' error
    run_cmd(f"sudo ip route add {vpc2_cidr} via 192.168.10.2")

    # 6. Add Static Route to VPC2 Bridge (Route to VPC1 CIDR via peering IP1)
    # FIX: Remove 'dev {br2}' to avoid 'invalid gateway' error
    run_cmd(f"sudo ip route add {vpc1_cidr} via 192.168.10.1")

    print(f"✅ Peering established between {vpc1_name} and {vpc2_name}. Routes configured.")


# --- Part 4 Logic Functions (Flow Logging) ---
def start_flow_log(vpc_name):
    """Starts capturing traffic (Flow Log) on the VPC bridge in the background."""
    print(f"--- Starting Flow Log for {vpc_name} ---")
    bridge_name = f"br-{vpc_name}"
    log_file = f"/tmp/{vpc_name}_flow.log"
    pid_file = f"/tmp/{vpc_name}_flow.pid"

    # tcpdump command to capture traffic and run in background, saving PID
    command = f"sudo tcpdump -i {bridge_name} -w {log_file} -Z root -vv >/dev/null 2>&1 & echo $! > {pid_file}"
    
    try:
        # We run this command directly via the shell to manage the background process and PID
        subprocess.run(command, shell=True, check=True)
        print(f"✅ Flow Log started on {bridge_name}. Log file: {log_file}")
    except subprocess.CalledProcessError as e:
        print(f"Error starting tcpdump: {e}")
        sys.exit(1)


def stop_flow_log(vpc_name, display=False):
    """Stops the flow logging process and optionally displays the logs."""
    print(f"--- Stopping Flow Log for {vpc_name} ---")
    pid_file = f"/tmp/{vpc_name}_flow.pid"
    log_file = f"/tmp/{vpc_name}_flow.log"
    
    try:
        # Read the PID of the background process
        with open(pid_file, 'r') as f:
            pid = f.read().strip()
            
        # Kill the process
        run_cmd(f"sudo kill {pid}")
        
        # Remove the PID file
        os.remove(pid_file)

        if display:
            print("\n--- Displaying Captured Flow Log (Metadata) ---")
            # Use tcpdump -r to read the binary log file and display readable flow summaries
            run_cmd(f"sudo tcpdump -r {log_file} -nn")
            
        print(f"✅ Flow Log stopped. Log file remains at {log_file}")
        
    except FileNotFoundError:
        print(f"Error: Flow Log for {vpc_name} not running (PID file {pid_file} not found).")
    except Exception as e:
        print(f"Error stopping Flow Log: {e}")


# --- Main CLI Logic ---
def main():
    parser = argparse.ArgumentParser(description="VPC-CTL: Manage Linux Virtual Private Clouds")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # --- Part 1 Commands ---
    parser_create_vpc = subparsers.add_parser("create-vpc", help="Create a new VPC")
    parser_create_vpc.add_argument("--name", required=True, help="Unique name for the VPC (e.g., vpc1)")
    parser_create_vpc.add_argument("--cidr", required=True, help="Base CIDR for the VPC (e.g., 10.0.0.0/16)")

    parser_create_subnet = subparsers.add_parser("create-subnet", help="Create a new subnet in a VPC")
    parser_create_subnet.add_argument("--vpc-name", required=True, help="Name of the VPC to attach to")
    parser_create_subnet.add_argument("--name", required=True, help="Unique name for the subnet (e.g., pub1)")
    parser_create_subnet.add_argument("--cidr", required=True, help="CIDR for the subnet (e.g., 10.0.1.0/24)")

    parser_delete_vpc = subparsers.add_parser("delete-vpc", help="Delete a VPC and all its resources")
    parser_delete_vpc.add_argument("--name", required=True, help="Name of the VPC to delete")

    # --- Part 2 Commands (NAT) ---
    parser_enable_nat = subparsers.add_parser("enable-nat", help="Enable NAT (Internet Gateway) for a subnet")
    parser_enable_nat.add_argument("--cidr", required=True, help="CIDR of the subnet to make public (e.g., 10.0.1.0/24)")
    parser_enable_nat.add_argument("--out-if", required=True, help="Host's outbound network interface (e.g., eth0)")

    parser_disable_nat = subparsers.add_parser("disable-nat", help="Disable NAT (Internet Gateway) for a subnet")
    parser_disable_nat.add_argument("--cidr", required=True, help="CIDR of the subnet to make internal (e.g., 10.0.1.0/24)")
    parser_disable_nat.add_argument("--out-if", required=True, help="Host's outbound network interface (e.g., eth0)")

    # --- Part 3 Commands (Isolation & Peering) ---
    parser_set_fw = subparsers.add_parser("set-subnet-firewall", help="Applies a simple firewall rule (NACL) to a subnet.")
    parser_set_fw.add_argument("--vpc-name", required=True, help="Name of the VPC.")
    parser_set_fw.add_argument("--subnet-name", required=True, help="Name of the subnet.")
    parser_set_fw.add_argument("--action", required=True, choices=['BLOCK', 'ALLOW_ALL'], help="Action to take: BLOCK (e.g., ICMP) or ALLOW_ALL (reset).")

    parser_peer = subparsers.add_parser("peer-vpcs", help="Connects two VPCs using a peering link.")
    parser_peer.add_argument("--vpc1-name", required=True, help="Name of the first VPC.")
    parser_peer.add_argument("--vpc2-name", required=True, help="Name of the second VPC.")
    parser_peer.add_argument("--vpc1-cidr", required=True, help="CIDR of the first VPC (e.g., 10.0.0.0/16).")
    parser_peer.add_argument("--vpc2-cidr", required=True, help="CIDR of the second VPC (e.g., 10.1.0.0/16).")
    
    # --- NEW: Part 4 Commands (Flow Logging) ---
    parser_start_log = subparsers.add_parser("start-flow-log", help="Starts VPC flow logging (tcpdump) on a bridge.")
    parser_start_log.add_argument("--vpc-name", required=True, help="Name of the VPC to log traffic from (e.g., vpc1).")
    
    parser_stop_log = subparsers.add_parser("stop-flow-log", help="Stops VPC flow logging and shows results.")
    parser_stop_log.add_argument("--vpc-name", required=True, help="Name of the VPC logging traffic.")
    parser_stop_log.add_argument("--display", action="store_true", help="Display the captured logs after stopping.")

    args = parser.parse_args()

    # --- Dispatch to the correct function ---
    if args.command == "create-vpc":
        create_vpc(args.name, args.cidr)
    elif args.command == "create-subnet":
        create_subnet(args.vpc_name, args.name, args.cidr)
    elif args.command == "delete-vpc":
        delete_vpc(args.name)
    elif args.command == "enable-nat":
        enable_nat(args.cidr, args.out_if)
    elif args.command == "disable-nat":
        disable_nat(args.cidr, args.out_if)
    elif args.command == "set-subnet-firewall": 
        set_subnet_firewall(args.vpc_name, args.subnet_name, args.action)
    elif args.command == "peer-vpcs": 
        peer_vpcs(args.vpc1_name, args.vpc2_name, args.vpc1_cidr, args.vpc2_cidr)
    elif args.command == "start-flow-log": # <-- NEW Dispatch
        start_flow_log(args.vpc_name)
    elif args.command == "stop-flow-log": # <-- NEW Dispatch
        stop_flow_log(args.vpc_name, args.display)
    else:
        parser.print_help()

if __name__ == "__main__":
    if os.geteuid() != 0:
        print("This script must be run as root or with sudo.")
        sys.exit(1)

    # Enable IP forwarding, a critical prerequisite for routing
    run_cmd("sudo sysctl -w net.ipv4.ip_forward=1")

    main()
