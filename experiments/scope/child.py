"""被测的新实例：把收到的信号与存活写进日志文件。"""
import os, signal, sys, threading, time

LOGF = sys.argv[1]
BLOCKED = {signal.SIGTERM, signal.SIGHUP}
signal.pthread_sigmask(signal.SIG_BLOCK, BLOCKED)
start = time.time()

def log(msg):
    with open(LOGF, "a", encoding="utf-8") as fh:
        fh.write(msg + "\n")
        fh.flush()

def watch():
    while True:
        try:
            info = signal.sigwaitinfo(BLOCKED)
        except InterruptedError:
            continue
        pid = int(getattr(info, "si_pid", 0) or 0)
        try:
            comm = open("/proc/%d/comm" % pid).read().strip()
        except OSError:
            comm = "?"
        log("SIGNAL %d sender=%d[%s] t=%.2f" % (info.si_signo, pid, comm, time.time() - start))

log("START pid=%d cgroup=%s" % (os.getpid(), open("/proc/self/cgroup").read().strip().splitlines()[-1]))
threading.Thread(target=watch, daemon=True).start()
time.sleep(12)
log("SURVIVED t=12.00")
