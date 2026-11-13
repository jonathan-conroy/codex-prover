-- Replace this with a Host entry from your local ~/.ssh/config.
set sshHost to "your-vps"
set localPort to "8082"
set remotePort to "8082"
set socketPath to POSIX path of (path to home folder) & ".ssh/codex-prover-control"
set idleLifetime to "60m"

try
	do shell script "/usr/bin/ssh -S " & quoted form of socketPath & " -O check " & quoted form of sshHost & " </dev/null >/dev/null 2>&1"
on error
	do shell script "/bin/rm -f " & quoted form of socketPath
	do shell script "/usr/bin/ssh -M -N -f -S " & quoted form of socketPath & " -o ControlPersist=" & idleLifetime & " -o BatchMode=yes -o ConnectTimeout=10 -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -L " & localPort & ":127.0.0.1:" & remotePort & " " & quoted form of sshHost & " </dev/null >/dev/null 2>&1"
end try
open location "http://localhost:" & localPort
