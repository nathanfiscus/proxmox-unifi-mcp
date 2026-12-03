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
      "headers": { "Authorization": "Bearer <mcp-token>" }
    }
  }
}
```

The HTTP endpoint uses bearer authentication but does not have TLS enabled. Keep it on a trusted network or VPN; put it behind an authenticating TLS proxy before exposing it beyond that network.

### Claude Desktop and ChatGPT

The installer provides **Streamable HTTP with a static bearer token**, not OAuth. The client must support Streamable HTTP and send the bearer token in an `Authorization` header. A client that only offers OAuth or unauthenticated access cannot connect directly to this server.

**Claude Desktop:** If your version/account provides remote MCP connectors and lets you supply a bearer token, use the MCP endpoint and token printed by the installer. Otherwise, Claude Desktop can use the [`mcp-remote`](https://github.com/geelen/mcp-remote) bridge from its `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`; Windows: `%APPDATA%\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "unifi": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "http://<lxc-ip>:<mcp-port>/mcp",
        "--header",
        "Authorization: Bearer ${UNIFI_MCP_TOKEN}"
      ],
      "env": {
        "UNIFI_MCP_TOKEN": "<mcp-token>"
      }
    }
  }
}
```

Replace the endpoint and token placeholders with the values printed by the installer. Use the complete bearer token, including its `viewer:` or `operator:` prefix. Save the file and restart Claude Desktop. The computer running Claude Desktop must be able to reach the LXC. The bridge does not make the endpoint public or add TLS.

**ChatGPT Desktop:** Use the custom MCP connector option available to your ChatGPT account/workspace and provide the endpoint and bearer token if the connector supports bearer-token authentication. A ChatGPT-hosted connector needs a publicly reachable HTTPS endpoint; an LXC address reachable only on your LAN or private VPN will not work. If the connector offers only OAuth or no authentication, it is not compatible directly: this installer does not implement OAuth, and the server will reject unauthenticated requests. You would need an OAuth-capable gateway that forwards authenticated requests to the MCP endpoint.

For access from outside your home network, connect through a VPN or put the endpoint behind a TLS-enabled tunnel/reverse proxy. This tunnel/proxy is external to the installer. A tunnel only provides network reachability; it does not add OAuth or translate authentication. Do not expose the installer's plain-HTTP endpoint directly to the public internet or disable its bearer authentication.

#### Example: publish the endpoint with Cloudflare Tunnel

This example gives a ChatGPT-hosted connector a public HTTPS URL without opening an inbound port on your router. It requires a Cloudflare account and a domain managed by Cloudflare. Cloudflare Tunnel is a third-party service; the installer does not create or manage it. Traffic is routed through Cloudflare, so review its service and privacy terms before using it.

1. Install the MCP server and note the LXC IP address, MCP port, and complete bearer token printed at the end.
2. In the [Cloudflare Zero Trust dashboard](https://one.dash.cloudflare.com/), create a **Cloudflare Tunnel**. Select `cloudflared` as the connector and follow the dashboard's instructions to install and run it on an always-on Debian host that can reach the LXC. The Proxmox host is one option. Keep the tunnel token private; it grants control of the tunnel.
3. In the tunnel's **Public Hostnames** (or **Published application routes**) settings, add a hostname such as `mcp.example.com`. Select a domain in your Cloudflare account and set the service type to `HTTP`, with the URL `http://<lxc-ip>:<mcp-port>` (for example, `http://192.168.1.50:3000`). The connector host must be able to reach that address. Do not add `/mcp` to the origin URL.
4. Wait for the connector to show as healthy. The client endpoint is `https://mcp.example.com/mcp`; Cloudflare terminates public HTTPS and forwards requests through the tunnel to the LXC.
5. In your MCP client, use that HTTPS endpoint and set the authorization header to `Bearer` followed by the complete token printed by the installer, including its `viewer:` or `operator:` prefix. Do not put the token in the URL.

Do not add a Cloudflare Access login page or other interactive authentication in front of this hostname unless the MCP client supports that authentication flow; hosted connectors generally cannot complete a browser login. Keep the MCP server's bearer authentication enabled. A public hostname is reachable by anyone, but only requests with a valid MCP bearer token should be accepted by the server. To use the server only from your own devices, a private VPN such as Tailscale avoids publishing a public hostname; ChatGPT-hosted connectors cannot reach a private VPN or LAN address.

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
