"""Runtime headroom policy for the full 1200-node workflow, in GiB."""
FORMAL_MEMORY_WARN_GIB=6
FORMAL_MEMORY_STOP_GIB=4
FORMAL_MEMORY_CRITICAL_GIB=2

def formal_host_memory(available_gib):
 warnings=[];reasons=[]
 if available_gib<FORMAL_MEMORY_WARN_GIB:
  warnings.append(f'host memory headroom below {FORMAL_MEMORY_WARN_GIB}GiB; continuing under observation')
 if available_gib<FORMAL_MEMORY_STOP_GIB:
  reasons.append(f'host memory headroom below {FORMAL_MEMORY_STOP_GIB}GiB')
 critical=available_gib<FORMAL_MEMORY_CRITICAL_GIB
 if critical:reasons.append(f'E_MEMORY_CRITICAL: host memory headroom below {FORMAL_MEMORY_CRITICAL_GIB}GiB')
 return dict(warnings=warnings,reasons=reasons,critical=critical)
