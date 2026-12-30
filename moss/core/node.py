import subprocess, os, socket

def _run_gpu_probe(timeout: float = 2.0) -> str:
    """Run nvidia-smi with a hard cap, killing the whole process group on timeout.

    nvidia-smi can hang in D-state under heavy GPU contention; without a process-group
    kill, subprocess.run() leaves the stuck child (and any grandchildren holding the
    stdout pipe) behind, leaking processes and blocking the caller well past the timeout.
    We never drain after the kill: a D-state child cannot be reaped promptly, and
    waiting on its pipe would defeat the point of the cap.
    """
    import signal
    try:
        proc = subprocess.Popen(
            ["nvidia-smi", "--query-gpu=index,memory.used,memory.total", "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
    except Exception:
        return ""
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        # Detach pipes so GC does not block on a stuck child.
        for f in (proc.stdout, proc.stderr):
            try:
                f and f.close()
            except Exception:
                pass
        return ""
    return out or ""


def probe_local_node(include_gpu: bool = True) -> dict:
    """Probe local machine capabilities.

    include_gpu=False skips the (potentially slow/hanging) nvidia-smi subprocess
    entirely — use it for cheap liveness checks like /worker/v1/health that must
    not block on GPU probing. GPU/disk/CPU info stays available via /api/route/nodes.
    """
    result = {
        "ip": _get_ip(),
        "hostname": socket.gethostname(),
        "gpu_count": 0,
        "gpu_free": 0,
        "gpu_mem_free_mb": 0,
        "cpu_count": os.cpu_count() or 1,
        "cpu_percent": _get_cpu_percent(),
        "disk_percent": _get_disk_percent(),
        "is_local": True,
    }
    if not include_gpu:
        return result
    out = _run_gpu_probe()
    if out:
        try:
            gpus = [l.strip().split(", ") for l in out.strip().split("\n") if l.strip()]
            result["gpu_count"] = len(gpus)
            free = 0
            free_mem = 0
            for g in gpus:
                if len(g) >= 3:
                    used, total = int(g[1]), int(g[2])
                    if used < total * 0.1:
                        free += 1
                    free_mem += total - used
            result["gpu_free"] = free
            result["gpu_mem_free_mb"] = free_mem
        except Exception:
            pass
    return result

def _get_ip():
    try:
        out = subprocess.run(["hostname", "-i"], capture_output=True, text=True, timeout=3)
        if out.returncode == 0:
            ip = (out.stdout or "").strip().split()[0]
            if ip:
                return ip
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def _get_cpu_percent():
    try:
        with open("/proc/stat") as f:
            line = f.readline()
        parts = line.split()
        idle = int(parts[4])
        total = sum(int(p) for p in parts[1:])
        return round((1 - idle / total) * 100, 1)
    except Exception:
        return 0.0

def _get_disk_percent():
    try:
        st = os.statvfs("/")
        return round((1 - st.f_bavail / st.f_blocks) * 100, 1)
    except Exception:
        return 0.0
