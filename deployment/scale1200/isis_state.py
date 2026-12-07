"""FRR 8.1 IS-IS Level-2 adjacency summary parser."""
def up_interfaces(output):
    interfaces = set()
    in_domain = False
    for line in output.splitlines():
        text = line.strip()
        if text.startswith("Area "):
            in_domain = text == "Area OPENSN:"
            continue
        if not in_domain:
            continue
        fields = text.split()
        # System Id, Interface, L, State, Holdtime, SNPA
        if len(fields) >= 4 and fields[2] == "2" and fields[3].lower() == "up":
            interfaces.add(fields[1])
    return interfaces
