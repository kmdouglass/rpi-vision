# Connecting the Pi to the microscope PC

The Pi is not on the institute network. It talks to the microscope PC over a direct Ethernet cable: the Pi's Ethernet
port on one end, a USB-Ethernet adapter on the PC on the other. The PC keeps its own institute connection, and the
link between the two machines is private: nothing on it is routed anywhere else.

Over the link:

- **Now:** SSH and SFTP, to log in to the Pi and copy captures to the PC.
- **Planned:** an HTTP API served by the app on the Pi, for live preview, control and raw frames. Its first client
  will be Python software on the PC; a browser page comes second. See [http-api.md](http-api.md).

> **Status:** written before it was tried. The commands follow NetworkManager (which Raspberry Pi OS Trixie uses)
> and Windows 10/11 defaults. Correct this page where the hardware disagrees.

## Hardware

- A USB-Ethernet adapter on the PC. Any USB 3 gigabit adapter that Windows recognizes without a driver will do.
- An ordinary Ethernet cable from it to the Pi. A crossover cable is not needed: gigabit ports swap pairs themselves.

At gigabit speed the link moves about 110 MB/s, so a full-resolution raw frame (4056x3040, stored as uint16, about
25 MB) takes a quarter of a second, and the largest burst the app captures (512 MiB) about 5 s.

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
ip -4 address show eth0     # shows the 169.254.x.x address
```

IPv6 is off on the link so that `<hostname>.local` resolves only to the IPv4 address, which the HTTP API needs.
The priority makes this profile win over NetworkManager's default wired profile, which waits for a DHCP server that
the link does not have. If the Pi is ever plugged into a network with DHCP, bring the default profile up instead
(`nmcli connection` lists them).

**Names.** The Pi announces itself as `<hostname>.local` over mDNS (`hostname` on the Pi prints the name). Windows
10 and 11 resolve `.local` names, so `ping <hostname>.local` from the PC should answer. If it does not, use the
address that `ip -4 address show eth0` printed; it stays the same as long as no other machine on the link claims it.

### Keep the link private

- **Do not turn on Internet Connection Sharing** for the adapter on Windows. The link stays a private connection
  between two machines, and the Pi stays off the institute network.
- Windows files the link under *Unidentified network*, with the *Public* firewall profile. That blocks connections
  into the PC, which nothing here needs: the PC is always the client.
- The institute connection stays the PC's default route, since the link has no gateway.
- If the Pi also has Wi-Fi configured, its SSH server, and the HTTP API when it comes, can be reached there too.
  Turn Wi-Fi off on the Pi if it is not needed (`nmcli radio wifi off`).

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

## Planned: the HTTP API

The app on the Pi will serve an HTTP API on the link, for Python software on the PC: settings, raw frames with their
metadata, captures saved on the Pi, and a live view. It answers only on the link and refuses unknown host names, and
it has no authentication, which is acceptable only because the link connects two machines and nothing else. The
design is in [http-api.md](http-api.md).

If the PC has a proxy configured (common on institute networks), exclude the Pi from it, or Python's `requests` will
send the API's requests to the proxy: set `NO_PROXY=.local,169.254.0.0/16`, or create the client's session with
`trust_env = False`.
