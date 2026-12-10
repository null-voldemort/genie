# Genie

Genie is a small Python command-line tool for simulating multiple CWMP/TR-069 routers in a test environment. It gives each simulated device sample identity, network, uptime, and traffic information, then reports that state to an ACS (Auto Configuration Server). A terminal dashboard shows device status and recent activity.

> **Use only in an isolated lab or against an ACS you are authorized to test.** This project can send device-management traffic to its configured endpoint. Before running it, replace the endpoint and credentials in `toolkit.py` with values for your own test setup. Never use real production credentials or data.

## What's inside

- `toolkit.py` — simulator, CWMP message handling, connection-request listener, and terminal dashboard.
- `routers.json` — saved router definitions used when the program starts. Review and replace the example records before use.
- `wan.txt` and `ip.txt` — paired network-prefix lists used when assigning simulated addresses. Use only ranges appropriate for your isolated test network.

## Before you start

The project does not currently include a dependency manifest. It uses Python 3 and the `requests`, `lxml`, and `rich` packages. Install these in a virtual environment, then inspect and update the configuration in `toolkit.py` before starting the simulator:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install requests lxml rich
```

On Windows, activate the environment with `.venv\\Scripts\\activate`.

Once the endpoint, credentials, and sample data have been replaced with test-only values, start the program with:

```bash
python toolkit.py
```

The program asks for a tunnel URL and starts a local connection-request listener on port `7547`. Make sure the listener and any tunnel are exposed only as intended for your authorized test setup.

## Dashboard commands

- `add` — add a simulated router.
- `delete` — remove a router by its MAC address.
- `exit` — leave the dashboard.

Router definitions are saved to `routers.json` so they can be loaded on a later run.

## A note on scope

This is a lightweight simulator, not a production router implementation or a security-hardened service. Keep it on infrastructure you control, use synthetic data, and avoid exposing its listener to the public internet. The checked-in configuration and source should be reviewed for credentials and identifying data before sharing or running.
