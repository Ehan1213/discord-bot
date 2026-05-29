import asyncio
import os
import re
from datetime import datetime

import discord
import docker

TOKEN = os.environ.get("DISCORD_TOKEN")
ALLOWED_CHANNEL = os.environ.get("ALLOWED_CHANNEL", "")
SHUTDOWN_MINUTES = int(os.environ.get("SHUTDOWN_MINUTES", "30"))
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)
docker_client = docker.from_env()

last_seen_players = {
    "minecraft-java": None,
    "minecraft-bedrock": None,
}
warned = {
    "minecraft-java": False,
    "minecraft-bedrock": False,
}


def get_container_status(name):
    try:
        container = docker_client.containers.get(name)
        return container.status
    except docker.errors.NotFound:
        return "not found"
    except Exception as e:
        return f"error: {e}"


async def run_docker(action, container_name):
    try:
        container = docker_client.containers.get(container_name)
        if action == "start":
            container.start()
        elif action == "stop":
            container.stop()
        return True
    except Exception as e:
        print(f"Docker error: {e}")
        return False


def get_java_player_count():
    try:
        container = docker_client.containers.get("minecraft-java")
        if container.status != "running":
            return 0, []
        result = container.exec_run("rcon-cli list")
        output = result.output.decode("utf-8", errors="ignore").strip()
        print(f"Java list output: {output}")

        # Match "There are X of a max of Y players online: name1, name2"
        match = re.search(r"There are (\d+) of a max", output)
        count = int(match.group(1)) if match else 0

        # Extract player names if present
        players = []
        if ":" in output:
            names_part = output.split(":", 1)[1].strip()
            if names_part:
                players = [n.strip() for n in names_part.split(",") if n.strip()]

        return count, players
    except Exception as e:
        print(f"Java player count error: {e}")
        return 0, []


def get_bedrock_player_count():
    try:
        container = docker_client.containers.get("minecraft-bedrock")
        if container.status != "running":
            return 0, []

        # Bedrock doesn't support synchronous rcon — read logs instead
        # Look for connect/disconnect events in recent logs
        logs = container.logs(tail=50).decode("utf-8", errors="ignore")
        print(f"Bedrock recent logs: {logs[-500:]}")

        # Count connected players by tracking joins vs leaves
        connected = set()
        for line in logs.split("\n"):
            # Player connected
            join_match = re.search(r"Player connected:\s*([^,]+)", line)
            if join_match:
                connected.add(join_match.group(1).strip())
            # Player disconnected
            leave_match = re.search(r"Player disconnected:\s*([^,]+)", line)
            if leave_match:
                connected.discard(leave_match.group(1).strip())

        return len(connected), list(connected)
    except Exception as e:
        print(f"Bedrock player count error: {e}")
        return 0, []


async def get_alert_channel():
    if not ALLOWED_CHANNEL:
        return None
    channel = client.get_channel(int(ALLOWED_CHANNEL))
    return channel


async def check_and_shutdown(container_name, player_count, display_name):
    channel = await get_alert_channel()
    now = datetime.now()

    if player_count > 0:
        last_seen_players[container_name] = now
        warned[container_name] = False
        return

    if last_seen_players[container_name] is None:
        last_seen_players[container_name] = now
        return

    empty_for = now - last_seen_players[container_name]
    minutes_empty = empty_for.total_seconds() / 60
    minutes_remaining = SHUTDOWN_MINUTES - minutes_empty

    if minutes_empty >= SHUTDOWN_MINUTES / 2 and not warned[container_name]:
        warned[container_name] = True
        if channel:
            await channel.send(
                f"⚠️ **{display_name}** has been empty for "
                f"{int(minutes_empty)} minutes. "
                f"Shutting down in {int(minutes_remaining)} minutes "
                f"if no one joins."
            )

    if minutes_empty >= SHUTDOWN_MINUTES:
        status = get_container_status(container_name)
        if status == "running":
            if channel:
                await channel.send(
                    f"💤 **{display_name}** has been empty for "
                    f"{SHUTDOWN_MINUTES} minutes. Shutting down to save resources.\n"
                    f"Use `!{container_name.split('-')[1]} start` to restart."
                )
            await run_docker("stop", container_name)
            last_seen_players[container_name] = None
            warned[container_name] = False


@client.event
async def on_ready():
    print(f"Bot connected as {client.user}")
    client.loop.create_task(monitor_servers())


async def monitor_servers():
    await client.wait_until_ready()
    print("Server monitor started.")
    while not client.is_closed():
        try:
            java_status = get_container_status("minecraft-java")
            if java_status == "running":
                java_count, _ = get_java_player_count()
                print(f"Java players: {java_count}")
                await check_and_shutdown("minecraft-java", java_count, "Java Server")

            bedrock_status = get_container_status("minecraft-bedrock")
            if bedrock_status == "running":
                bedrock_count, _ = get_bedrock_player_count()
                print(f"Bedrock players: {bedrock_count}")
                await check_and_shutdown(
                    "minecraft-bedrock", bedrock_count, "Bedrock Server"
                )

        except Exception as e:
            print(f"Monitor error: {e}")

        await asyncio.sleep(CHECK_INTERVAL)


@client.event
async def on_message(message):
    if message.author == client.user:
        return

    if ALLOWED_CHANNEL and str(message.channel.id) != ALLOWED_CHANNEL:
        return

    cmd = message.content.lower().strip()

    if cmd == "!bedrock start":
        status = get_container_status("minecraft-bedrock")
        if status == "running":
            await message.channel.send("Bedrock server is already running.")
            return
        await message.channel.send("Starting Bedrock server...")
        success = await run_docker("start", "minecraft-bedrock")
        if success:
            last_seen_players["minecraft-bedrock"] = datetime.now()
            warned["minecraft-bedrock"] = False
            await asyncio.sleep(10)
            await message.channel.send(
                "Bedrock server is online! Connect at `dellhomelab.duckdns.org:19132`"
            )
        else:
            await message.channel.send("Failed to start Bedrock server.")

    elif cmd == "!bedrock stop":
        status = get_container_status("minecraft-bedrock")
        if status != "running":
            await message.channel.send("Bedrock server is not running.")
            return
        await message.channel.send("Stopping Bedrock server...")
        success = await run_docker("stop", "minecraft-bedrock")
        if success:
            last_seen_players["minecraft-bedrock"] = None
            warned["minecraft-bedrock"] = False
            await message.channel.send("Bedrock server stopped.")
        else:
            await message.channel.send("Failed to stop Bedrock server.")

    elif cmd == "!java start":
        status = get_container_status("minecraft-java")
        if status == "running":
            await message.channel.send("Java server is already running.")
            return
        await message.channel.send("Starting Java server...")
        success = await run_docker("start", "minecraft-java")
        if success:
            last_seen_players["minecraft-java"] = datetime.now()
            warned["minecraft-java"] = False
            await asyncio.sleep(15)
            await message.channel.send(
                "Java server is online! Connect at `dellhomelab.duckdns.org:25565`"
            )
        else:
            await message.channel.send("Failed to start Java server.")

    elif cmd == "!java stop":
        status = get_container_status("minecraft-java")
        if status != "running":
            await message.channel.send("Java server is not running.")
            return
        await message.channel.send("Stopping Java server...")
        success = await run_docker("stop", "minecraft-java")
        if success:
            last_seen_players["minecraft-java"] = None
            warned["minecraft-java"] = False
            await message.channel.send("Java server stopped.")
        else:
            await message.channel.send("Failed to stop Java server.")

    elif cmd == "!status":
        bedrock_status = get_container_status("minecraft-bedrock")
        java_status = get_container_status("minecraft-java")

        java_count, java_players = (
            get_java_player_count() if java_status == "running" else (0, [])
        )
        bedrock_count, bedrock_players = (
            get_bedrock_player_count() if bedrock_status == "running" else (0, [])
        )

        java_emoji = "🟢" if java_status == "running" else "🔴"
        bedrock_emoji = "🟢" if bedrock_status == "running" else "🔴"

        # Build player name strings
        java_names = f": {', '.join(java_players)}" if java_players else ""
        bedrock_names = f": {', '.join(bedrock_players)}" if bedrock_players else ""

        # Build shutdown timer strings
        java_timer = ""
        bedrock_timer = ""

        if (
            java_status == "running"
            and java_count == 0
            and last_seen_players["minecraft-java"]
        ):
            empty_for = (
                datetime.now() - last_seen_players["minecraft-java"]
            ).total_seconds() / 60
            remaining = max(0, SHUTDOWN_MINUTES - empty_for)
            java_timer = f" — auto-shutdown in {int(remaining)}m"

        if (
            bedrock_status == "running"
            and bedrock_count == 0
            and last_seen_players["minecraft-bedrock"]
        ):
            empty_for = (
                datetime.now() - last_seen_players["minecraft-bedrock"]
            ).total_seconds() / 60
            remaining = max(0, SHUTDOWN_MINUTES - empty_for)
            bedrock_timer = f" — auto-shutdown in {int(remaining)}m"

        await message.channel.send(
            f"**Server Status**\n"
            f"{java_emoji} Java: `{java_status}` — {java_count} player(s){java_names}{java_timer}\n"
            f"{bedrock_emoji} Bedrock: `{bedrock_status}` — {bedrock_count} player(s){bedrock_names}{bedrock_timer}"
        )

    elif cmd == "!help":
        await message.channel.send(
            "**Minecraft Bot Commands**\n"
            "`!status` — server status, player counts and shutdown timers\n"
            "`!bedrock start` — start Bedrock server\n"
            "`!bedrock stop` — stop Bedrock server\n"
            "`!java start` — start Java server\n"
            "`!java stop` — stop Java server\n\n"
            f"Servers auto-shutdown after {SHUTDOWN_MINUTES} minutes with no players."
        )


client.run(TOKEN)
