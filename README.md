# Proxmox UniFi MCP

Install the [UniFi MCP server](https://github.com/enuno/unifi-mcp-server) into a new Debian LXC on Proxmox VE. The installer configures the server as an authenticated Streamable HTTP service and lets you choose which MCP tool profile and optional services to run.

## Use this repo with Proxmox

This repository contains the installer; it is not the MCP server itself. Run it on the **Proxmox VE host**, from the node's Shell in the Proxmox web UI or over SSH as `root`—not inside an existing LXC or on your MCP client computer.

To start from the Proxmox web interface, select your Proxmox node in the left-hand tree and open **Shell**. The installer can be launched directly from the repository, so you do not need to install Git or clone the repo onto the Proxmox host.

Before starting, make sure the node has internet access, a network bridge (commonly `vmbr0`), and storage for both LXC root disks and container templates. The installer creates a new unprivileged Debian 12 LXC matching the node's architecture, with DHCP networking, installs the MCP server as a system service, and starts it automatically when the container boots.

Run this command in the Proxmox node shell as `root`:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/nathanfiscus/proxmox-unifi-mcp/master/proxmox-install.sh)"
```

The command downloads and runs the installer from this repository's `master` branch. The script checks that it is running as root on Proxmox, then prompts for the container ID, storage, network bridge, CPU, memory, disk, UniFi API details, tool profile, MCP HTTP port (default `3000`), and optional add-ons. Review the summary and confirm to create the LXC. The node needs `curl` and internet access to download the installer, Debian template, and Python packages; selecting Docker add-ons also downloads Docker packages and images.

When installation completes, note the LXC IP address, MCP endpoint, and bearer token printed by the installer. Add the endpoint and token to an MCP client on a machine that can reach the LXC over the network. The **Manage the service** commands below are run on the Proxmox node to administer the new container.

### MCP configuration

- Choose `local` for the full local controller API, or `cloud-v1` / `cloud-ea` for UniFi's cloud APIs.
- Enter the UniFi API key when prompted, then enter it again to confirm the paste. Both inputs are hidden, and the installer reports that the key was confirmed without displaying it. For local mode, also enter the controller host and port.
- TLS certificate verification stays enabled for local mode. You can explicitly disable it if the controller uses a self-signed certificate; this is less secure.
- Choose one or more comma-separated MCP tool profiles: `minimal` (default), `network`, `devices`, `security`, `system`, `protect`, `mobility`, `innerspace`, `carrier`, or `all`. For example, enter `network,protect` to expose both sets without the other profile tools. `all` must be selected by itself.
- Site Manager cloud tools are a separate optional setting.
- The server starts read-only. You can explicitly opt in to registering tools that can change your UniFi network.
- The generated MCP token is scoped as `viewer` by default, or `operator` if you enable write tools. Destructive operations still require a separately authorized admin token.
- The installer generates an MCP bearer token and stores the server configuration in `/etc/unifi-mcp-server.env` inside the LXC, readable only by root and the service account.

The installer prints the MCP endpoint and bearer token at completion. Configure an MCP client that supports Streamable HTTP and custom authorization headers with:

```json
{
  "mcpServers": {
    "unifi": {
      "url": "http://<lxc-ip>:<mcp-port>/mcp",
      "headers": { "Authorization": "Bearer <printed-token>" }
    }
  }
}
```

The HTTP endpoint uses bearer authentication but does not have TLS enabled. Keep it on a trusted network or VPN; put it behind an authenticating TLS proxy before exposing it beyond that network.

### Optional add-ons

The installer can also install:

- **Redis response cache** — installs the Redis Python client and runs Redis in Docker, listening only on the LXC loopback interface.
- **MCP Toolbox dashboard** — runs in Docker on port `8080`, with generated credentials. An Agnost organization ID is optional; without one, telemetry is disabled. If supplied, dashboard metrics are enabled with input and output collection disabled.

Docker is installed and LXC nesting is enabled only if an add-on is selected. Do not forward the dashboard port to the public internet; restrict it to a trusted network and use a TLS proxy if remote access is needed.

## Manage the service

Replace `<ctid>` with the Proxmox container ID:

```bash
pct exec <ctid> -- systemctl status unifi-mcp-server
pct exec <ctid> -- journalctl -u unifi-mcp-server -f
pct exec <ctid> -- systemctl restart unifi-mcp-server
```

The server runs as the `unifi-mcp` system user. The UniFi API key and MCP bearer token are stored in the LXC's root-owned environment file.

To update the UniFi API key later, edit `UNIFI_API_KEY` in the environment file as root inside the LXC, then restart the service:

```bash
pct exec <ctid> -- nano /etc/unifi-mcp-server.env
pct exec <ctid> -- systemctl restart unifi-mcp-server
```

Replace only the value of `UNIFI_API_KEY` and keep it double-quoted, escaping any backslashes or double quotes in the key. The file is restricted to root and the service account; do not make it world-readable. Check the service logs if the server cannot connect to UniFi:

```bash
pct exec <ctid> -- journalctl -u unifi-mcp-server -n 50 --no-pager
```
