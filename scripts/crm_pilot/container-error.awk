# Only emit fixed labels. Never print names, error text or command arguments.
# Supabase CLI v2.122.0 wraps ContainerCreate, ContainerStart and job exits
# separately. Classify the first wrapper and its own error, never a later line.
function cause(s) {
    if (s ~ /no space left|quota exceeded/) return "disk"
    if (s ~ /port is already allocated|address already in use|port is in use/) return "port-busy"
    if (s ~ /cannot assign requested address|cannot expose privileged port/) return "port-bind"
    if (s ~ /host-gateway|host gateway/) return "host-gateway"
    if (s ~ /rootlesskit|rootlessport|slirp4netns|docker-proxy|userland proxy/) return "port-forwarder"
    if (s ~ /iptables|nftables|failed to program.*connectivity/) return "firewall"
    if (s ~ /apparmor|selinux|seccomp/) return "security-profile"
    if (s ~ /user namespace|uid_map|gid_map|subuid|subgid|lchown|not enough.*ids/) return "id-mapping"
    if (s ~ /cgroup|systemd|dbus|session bus/) return "cgroup-session"
    if (s ~ /no such image|image .*not found|manifest unknown/) return "image-missing"
    if (s ~ /already in use by container|container name.*in use/) return "name-conflict"
    if (s ~ /volume|copying.*data/) return "volume"
    if (s ~ /mount|bind source|invalid bind|overlay/) return "mount"
    if (s ~ /network|endpoint|veth|address pool/) return "network"
    if (s ~ /client version|api version/) return "api-version"
    if (s ~ /permission denied|operation not permitted/) return "permission"
    if (s ~ /no such file|executable file not found/) return "missing-file"
    if (s ~ /oci runtime|container process|create shim|create task/) return "runtime"
    if (s ~ /invalid argument|invalid parameter|invalid config/) return "invalid-config"
    if (s ~ /out of memory|oom killed|exit 137/) return "memory-or-kill"
    if (s ~ /timeout|deadline exceeded/) return "timeout"
    if (s ~ /exit [0-9]+/) return "process-exit"
    return "unknown"
}

{
    msg = tolower($0)
    if (daemon) {
        if (msg ~ /handler for post [^ ]*\/containers\/create[^ ]* returned error/) op = "create"
        else if (msg ~ /handler for post [^ ]*\/containers\/[^ /]+\/start[^ ]* returned error/) op = "start"
        else next
        sub(/^.* returned error: */, "", msg)
    } else {
        if (msg ~ /failed to create docker container:/) op = "create"
        else if (msg ~ /failed to start docker container [^:]+:/) op = "start"
        else if (msg ~ /error running container:/) op = "run"
        else next
        sub(/^.*(failed to create docker container|failed to start docker container [^:]+|error running container): */, "", msg)
    }
    prefix = daemon ? "daemon" : "container"
    print prefix "_op=" op
    print prefix "_cause=" cause(msg)
    # Retain the specific reason even when the outer context is a mount or network.
    if (msg ~ /permission denied|operation not permitted/) print prefix "_detail=permission"
    else if (msg ~ /read-only file system/) print prefix "_detail=read-only"
    else if (msg ~ /no such file or directory/) print prefix "_detail=missing-file"
    else if (msg ~ /invalid argument/) print prefix "_detail=invalid-argument"
    else if (msg ~ /not supported|unsupported/) print prefix "_detail=unsupported"
    exit
}
