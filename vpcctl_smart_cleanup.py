#!/usr/bin/env python3

import subprocess
import os
import sys

# --- Configuration (Minimal) ---
# The CIDR used for the public subnet (used to find and delete NAT rules)
PUBLIC_SUBNET_CIDR = "10.0.1.0/24" 
# The host interface used for NAT (e.g., eth0, ens5)
HOST_INTERFACE = "eth0"


# --- Helper Function ---
def run_cmd(command):
    """Helper function to run a shell command, suppressing non-critical errors."""
    try:
        # Use shell=True for complex commands/piping. Suppress output for clean execution.
        subprocess.run(command, shell=True, check=False, 
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except:
        pass

# --- Resource Discovery Functions ---

def discover_resources():
    """Dynamically finds all resources created by vpcctl.py using shell commands."""
    
    # 1. Discover all Network Namespaces matching 'ns-vpc' pattern
    try:
        ns_output = subprocess.check_output(
            "sudo ip netns list | grep 'ns-vpc' | awk '{print $1}'", shell=True
        ).decode().strip()
        namespaces = [n for n in ns_output.split('\n') if n]
    except subprocess.CalledProcessError:
        namespaces = []

    # 2. Discover all Veth links matching 'veth' or 'pv' patterns
    try:
        veth_output = subprocess.check_output(
            "sudo ip link show type veth | awk '{print $2}' | cut -d'@' -f1", shell=True
        ).decode().strip()
        # Filter for our naming conventions: veth-* or pv-*
        veth_links = [v for v in veth_output.split('\n') if v.startswith('veth-') or v.startswith('pv-')]
    except subprocess.CalledProcessError:
        veth_links = []
        
    # 3. Discover all Bridges matching 'br-vpc' pattern
    try:
        bridge_output = subprocess.check_output(
            "sudo ip link show type bridge | grep 'br-vpc' | awk '{print $2}' | cut -d':' -f1", shell=True
        ).decode().strip()
        bridges = [b for b in bridge_output.split('\n') if b]
    except subprocess.CalledProcessError:
        bridges = []
        
    return namespaces, veth_links, bridges

# --- Cleanup Logic ---

def cleanup_vpcs_and_subnets(namespaces, bridges):
    """Deletes discovered namespaces and bridges."""
    print("## 🗑️ Cleaning VPCs and Subnets...")
    
    # Delete Namespaces
    for ns in namespaces:
        print(f"   - Deleting namespace: {ns}")
        run_cmd(f"sudo ip netns delete {ns}")

    # Delete Bridges
    for bridge in bridges:
        print(f"   - Deleting bridge: {bridge}")
        run_cmd(f"sudo ip link set dev {bridge} down")
        run_cmd(f"sudo ip link del dev {bridge}")

def cleanup_peering_and_veth(veth_links):
    """Deletes discovered Veth devices."""
    print("## 🔗 Cleaning Peering and Veth Links...")
    
    for veth in veth_links:
        print(f"   - Deleting Veth link: {veth}")
        run_cmd(f"sudo ip link del dev {veth}")


def cleanup_nat_rules():
    """Removes the iptables NAT/FORWARD rules based on configured CIDR/IF."""
    print("## 🛡️ Cleaning NAT Rules...")
    
    # Attempt to delete the three iptables rules added by enable-nat
    print(f"   - Deleting iptables rules for {PUBLIC_SUBNET_CIDR} via {HOST_INTERFACE}")
    # 1. MASQUERADE (NAT) Rule
    run_cmd(f"sudo iptables -t nat -D POSTROUTING -s {PUBLIC_SUBNET_CIDR} -o {HOST_INTERFACE} -j MASQUERADE")
    # 2. FORWARD Chain Rules (Outbound)
    run_cmd(f"sudo iptables -D FORWARD -s {PUBLIC_SUBNET_CIDR} -o {HOST_INTERFACE} -j ACCEPT")
    # 3. FORWARD Chain Rules (Inbound/Established)
    run_cmd(f"sudo iptables -D FORWARD -i {HOST_INTERFACE} -d {PUBLIC_SUBNET_CIDR} -m state --state RELATED,ESTABLISHED -j ACCEPT")


def cleanup_flow_logs(bridges):
    """Stops any running tcpdump process by guessing the log/pid file name."""
    print("## 🪵 Cleaning Flow Logs...")
    
    for bridge in bridges:
        # Extract VPC name from bridge name (e.g., br-vpc1 -> vpc1)
        vpc_name = bridge.replace("br-", "")
        pid_file = f"/tmp/{vpc_name}_flow.pid"
        log_file = f"/tmp/{vpc_name}_flow.log"
        
        # Stop the running process if PID file exists
        if os.path.exists(pid_file):
            try:
                with open(pid_file, 'r') as f:
                    pid = f.read().strip()
                print(f"   - Killing tcpdump process PID: {pid} (VPC: {vpc_name})")
                run_cmd(f"sudo kill -9 {pid}")
            except:
                pass
            
            # Remove the temporary files
            os.remove(pid_file)
            print(f"   - Removing PID file: {pid_file}")
            
        if os.path.exists(log_file):
            os.remove(log_file)
            print(f"   - Removing Log file: {log_file}")


def main():
    if os.geteuid() != 0:
        print("This script must be run as root or with sudo.")
        sys.exit(1)
        
    print("--- 🚀 Starting Smart VPC Cleanup Script ---")
    
    # 1. DISCOVER RESOURCES
    namespaces, veth_links, bridges = discover_resources()
    
    print(f"Found {len(bridges)} VPC bridges, {len(namespaces)} subnets/namespaces, and {len(veth_links)} Veth links.")
    
    if not bridges and not namespaces:
        print("\n--- ℹ️ No VPC resources found matching expected patterns. ---")
    else:
        # 2. CLEAN UP
        cleanup_vpcs_and_subnets(namespaces, bridges)
        cleanup_peering_and_veth(veth_links)
        cleanup_nat_rules() # Static cleanup, as iptables is hard to query dynamically
        cleanup_flow_logs(bridges)

    print("\n--- ✅ Cleanup Complete. Your Linux networking stack is reset. ---")


if __name__ == "__main__":
    main()
