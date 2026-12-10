#!/usr/bin/python3
"""Root-owned narrow sudo helper. Only admits/revokes validated AIDs, never arbitrary shell."""
import json, re, subprocess, sys
if len(sys.argv)!=3 or sys.argv[1] not in ['admit','ensure-admitted','revoke'] or not re.fullmatch(r'b[a-z2-7]{40,100}',sys.argv[2]):
    sys.exit(2)
base=['/usr/sbin/runuser','-u','anet-hub','--','/opt/anet-hub/bin/anet-hub','--data','/var/lib/anet-hub']
if sys.argv[1] == 'ensure-admitted':
    # Registration and an admission-list entry have different lifetimes.
    result = subprocess.run(base + ['admissions', '--json'], capture_output=True, timeout=5)
    if result.returncode:
        sys.exit(1)
    entries = json.loads(result.stdout)['admitted']
    if not isinstance(entries, list):
        sys.exit(1)
    if any(entry['aid'] == sys.argv[2] for entry in entries):
        print('existing')
    else:
        subprocess.run(base + ['admit', sys.argv[2], '--label', 'agent-space'],
                       check=True, stdout=subprocess.DEVNULL, timeout=8)
        print('added')
    sys.exit(0)
args=['admit',sys.argv[2],'--label','agent-space'] if sys.argv[1]=='admit' else ['admissions','revoke',sys.argv[2]]
sys.exit(subprocess.run(base+args,timeout=12).returncode)
