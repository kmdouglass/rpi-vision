# Connecting the Pi to the microscope PC

The Pi is not on the institute network. It talks to the microscope PC over a direct Ethernet cable: the Pi's Ethernet
port on one end, a USB-Ethernet adapter on the PC on the other. The PC keeps its own institute connection, and the
link between the two machines is private: nothing on it is routed anywhere else.

Over the link:

- **Now:** SSH and SFTP, to log in to the Pi and copy captures to the PC.
- **The HTTP API** served by the app on the Pi (`rpi-vision gui --http` or `rpi-vision serve`), for control, raw
  frames and a live view. Its first client will be Python software on the PC; a browser page comes second. See
  [http-api.md](http-api.md).

Tested in December 2026 with a Raspberry Pi 5 on Raspberry Pi OS Trixie and a Windows PC with a USB-Ethernet
adapter.

## Hardware

- A USB-Ethernet adapter on the PC. Any USB 3 gigabit adapter that Windows recognizes without a driver will do.
- An ordinary Ethernet cable from it to the Pi. A crossover cable is not needed: gigabit ports swap pairs themselves.

At gigabit speed the link moves about 110 MB/s, so a full-resolution raw frame (4056x3040, stored as uint16, about
25 MB) takes a quarter of a second, and the largest burst the app captures (512 MiB) about 5 s. A test copy of
500 MiB with `scp` took 8 s, including the SSH login.

To check the speed, make a test file on the Pi (`head -c 500M /dev/urandom > /tmp/link-test.bin`) and time copying
it on the PC:

```powershell
Measure-Command { scp <user>@<hostname>.local:/tmp/link-test.bin $env:TEMP\ } | Select-Object TotalSeconds
```

Much more than 10 s means the adapter runs at 100 Mbit/s: check its speed under *Status* in `ncpa.cpl`, and try
another USB 3 port or cable. Delete the test file on both machines afterward.

## Addresses

With no router on the link, both machines take a link-local address in `169.254.0.0/16`, chosen by themselves and
checked against each other. This needs no DHCP server and no fixed addresses, and it cannot collide with the
institute network.

**Windows** does this on its own: an adapter that finds no DHCP server gives itself a `169.254.x.x` address after
a short wait (up to about a minute). Leave the adapter's IPv4 settings on *Obtain an IP address automatically*.

**The Pi** needs a NetworkManager profile for it, once. On the Pi:

```sh
sudo nmcli connection add type ethernet ifname eth0 con-name pc-link \
    ipv4.method link-local ipv6.method disabled connection.autoconnect-priority 10
sudo nmcli connection up pc-link
ip -4 address show eth0     # inet 169.254.x.x/16 ... scope link
ip -6 address show eth0     # prints nothing
ip route                    # 169.254.0.0/16 and 224.0.0.0/4 on eth0, no default route
```

IPv6 is off on the link so that `<hostname>.local` resolves only to the IPv4 address, which the HTTP API needs.
The priority makes this profile win over NetworkManager's default wired profile (`Wired connection 1`), which
waits for a DHCP server that the link does not have. That default profile is not saved: NetworkManager makes it only
for a port without a profile of its own, so once `pc-link` exists it is gone after the next reboot. For a network with
DHCP, use the `ics` profile from [Internet for updates](#internet-for-updates). The `224.0.0.0/4` route carries the
multicast that mDNS uses to announce the Pi's name. With no default route, the Pi has no internet access over the
link.

**Setting this up over SSH.** If you are logged in to the Pi over the cable already, through Internet Connection
Sharing (with NetworkManager's default profile), adding the profile does not take over the port, so the session
stays up. Reboot the Pi instead of running
`nmcli connection up`, and turn sharing off on the PC while it restarts (below); the Pi comes back on the link.

**Names.** The Pi announces itself as `<hostname>.local` over mDNS (`hostname` on the Pi prints the name). Windows
10 and 11 resolve `.local` names, so `ping <hostname>.local` from the PC should answer. If it does not, use the
address that `ip -4 address show eth0` printed; it stays the same as long as no other machine on the link claims it.

**Check it on the PC,** in PowerShell:

```powershell
ipconfig                                         # the adapter: Autoconfiguration IPv4 Address 169.254.x.x, no gateway
Resolve-DnsName <hostname>.local -Type A         # the Pi's 169.254.x.x address
Get-NetConnectionProfile | Format-Table Name, InterfaceAlias, NetworkCategory   # Unidentified network, Public
```

### Keep the link private

- **Do not leave Internet Connection Sharing on** for the adapter on Windows. Without it the link stays a private
  connection between two machines, and the Pi stays off the institute network. Turn it on only to update the Pi (see
  [Internet for updates](#internet-for-updates)).
- Windows files the link under *Unidentified network*, with the *Public* firewall profile. That blocks connections
  into the PC, which nothing here needs: the PC is always the client.
- The institute connection stays the PC's default route, since the link has no gateway.
- If the Pi also has Wi-Fi configured, its SSH server, and the HTTP API when it comes, can be reached there too.
  Turn Wi-Fi off on the Pi if it is not needed (`nmcli radio wifi off`).

### Internet for updates

On the link the Pi has no internet access, which `git pull` and `apt` need. To update it, share the PC's connection
for a while with Internet Connection Sharing (ICS).

When sharing is on, Windows gives the USB adapter the fixed address `192.168.137.1` and hands out addresses in
`192.168.137.0/24`, while the Pi stays on its link-local address until it is told to switch. The two cannot reach each
other in between, so the Pi's switch is scheduled first, over SSH, and the PC's change follows.

**Once, on the Pi:** a profile that takes its address from DHCP, and that comes up only when asked to, so that the Pi
still starts on `pc-link`:

```sh
sudo nmcli connection add type ethernet ifname eth0 con-name ics \
    ipv4.method auto ipv6.method disabled connection.autoconnect no
```

**To update:**

1. On the Pi, over SSH on the link, schedule the switch a minute ahead:

   ```sh
   sudo systemd-run --on-active=60 nmcli connection up ics
   ```

2. Within that minute, on the PC: open `ncpa.cpl`, then the *Properties* of the institute adapter, and on the
   *Sharing* tab tick *Allow other network users to connect through this computer's Internet connection*, choosing
   the USB adapter. The SSH session drops.
3. After the switch, find the Pi's new address. `<hostname>.local` does not resolve while sharing is on, so look in
   the PC's neighbor table, in PowerShell:

   ```powershell
   arp -a | findstr 192.168.137
   ```

   The entry other than `192.168.137.1` and `192.168.137.255` is the Pi. Log in with `ssh <user>@192.168.137.x`.
4. Update (`git pull`, `sudo apt ...`).
5. Schedule the return, then untick sharing on the PC within that time:

   ```sh
   sudo systemd-run --on-active=30 nmcli connection up pc-link
   ```

   Windows sets the USB adapter back to *Obtain an IP address automatically*; check that it did. After about a
   minute, `ssh <user>@<hostname>.local` works again.

If the switch fails, for example because sharing came on more than a minute late, the Pi gives up waiting for an
address after about 45 s and goes back to `pc-link`. Then run `sudo nmcli connection up ics` on the touch screen with
sharing on. To get back to the link from any state, turn sharing off and reboot the Pi: `ics` never starts on its own.

While sharing is on, the Pi can reach the institute network and the internet, though nothing there can connect to it.
The HTTP API does not answer then, since it answers only on link-local addresses.

## SSH and SFTP

Turn on the SSH server on the Pi, once: `sudo raspi-config`, then *Interface Options*, *SSH*.

Windows 10 and 11 include the OpenSSH client. In PowerShell on the PC, with `<user>` the account on the Pi:

```powershell
ssh <user>@<hostname>.local
```

To log in with a key instead of the password, make a key on the PC once and append its public half to the Pi's
`authorized_keys` (Windows has no `ssh-copy-id`):

```powershell
ssh-keygen -t ed25519
type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh <user>@<hostname>.local "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
```

**Copying captures.** Captures are in `~/rpi-vision-captures/<YYYYMMDD>/` on the Pi (see the README's *Files*):

```powershell
scp -r <user>@<hostname>.local:rpi-vision-captures/20261221 .
```

[WinSCP](https://winscp.net/) does the same with a graphical interface, over SFTP.

## The HTTP API

With `rpi-vision gui --http` or `rpi-vision serve`, the app on the Pi serves an HTTP API on the link, on port 8080,
for Python software on the PC: settings, raw frames with their metadata, captures saved on the Pi, and a live view.
To check it from the PC, open `http://<hostname>.local:8080/api/v1/state` in a browser. It answers only on the link
and refuses unknown host names, and it has no authentication, which is acceptable only because the link connects two
machines and nothing else. The API is described in [http-api.md](http-api.md).

If the PC has a proxy configured (common on institute networks), exclude the Pi from it, or Python's `requests` will
send the API's requests to the proxy: set `NO_PROXY=.local,169.254.0.0/16`, or create the client's session with
`trust_env = False`.
