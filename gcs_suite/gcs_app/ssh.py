"""
SSH helpers shared by Connection / Services / Pre-flight / Terminal pages.
Every page opens its OWN SSH connection in its OWN thread, so a slow or broken
session in one page can never freeze another page.
"""
import re
import shlex
import socket
import warnings

warnings.filterwarnings("ignore", message=".*TripleDES.*")  # noisy cryptography warning in paramiko

import paramiko  # noqa: E402

SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9@._:\-]{1,128}$")


class SSHError(Exception):
    """Error with a message that can be shown directly to the operator."""


def connect(profile, timeout=8.0):
    """Open an SSH connection from a saved profile dict. Raises SSHError with a friendly text."""
    host = profile.get("host", "").strip()
    port = int(profile.get("port") or 22)
    user = profile.get("username", "").strip()
    password = profile.get("password", "")
    if not host or not user:
        raise SSHError("Jetson IP and username are required.")
    client = paramiko.SSHClient()
    # Field network: the Jetson key is accepted on first use (same as typing 'yes' in ssh).
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host, port=port, username=user, password=password,
            timeout=timeout, banner_timeout=timeout, auth_timeout=timeout,
            look_for_keys=not password, allow_agent=not password,
        )
    except paramiko.AuthenticationException:
        client.close()
        raise SSHError("Login refused: wrong username or password.")
    except (socket.timeout, TimeoutError):
        client.close()
        raise SSHError(f"No answer from {host}:{port} (Jetson off, cable/radio link down, or wrong IP).")
    except paramiko.ssh_exception.NoValidConnectionsError:
        client.close()
        raise SSHError(f"{host}:{port} refused the connection (is the SSH server running?).")
    except (OSError, paramiko.SSHException) as e:
        client.close()
        raise SSHError(f"Cannot connect to {host}:{port}: {e}")
    transport = client.get_transport()
    if transport is not None:
        transport.set_keepalive(5)
    return client


def run(client, command, timeout=10.0, sudo_password=None):
    """Run a short command. Returns (exit_code, stdout, stderr)."""
    if sudo_password is not None:
        command = f"sudo -S -p '' {command}"
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    if sudo_password is not None:
        try:
            stdin.write(sudo_password + "\n")
            stdin.flush()
            stdin.channel.shutdown_write()  # EOF so a wrong password cannot hang the command
        except OSError:
            pass
    out = stdout.read().decode("utf-8", errors="replace")
    err = stderr.read().decode("utf-8", errors="replace")
    code = stdout.channel.recv_exit_status()
    return code, out, err


def normalize_service(name):
    name = name.strip()
    if not SERVICE_NAME_RE.match(name):
        raise ValueError("Use only letters, numbers and @ . _ : - (example: uav-vision.service)")
    return name


def q(text):
    return shlex.quote(text)
