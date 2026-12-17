"""UniFi DPI (Traffic Identification) category & application ID resolver."""

from typing import Dict, Optional, Tuple

DPI_CATEGORIES: Dict[int, str] = {
    0: "Instant Messaging",
    1: "P2P",
    3: "File Transfer",
    4: "Streaming Media",
    5: "Mail & Collaboration",
    6: "Voice over IP",
    7: "Database",
    8: "Gaming",
    9: "Network Management",
    10: "Remote Access",
    11: "Proxies & Tunnels",
    12: "Finance",
    13: "Web",
    14: "Security Update",
    15: "Web IM",
    17: "Business",
    18: "Network Protocols",
    19: "Network Protocols",
    20: "Network Protocols",
    23: "Private Protocols",
    24: "Social Networks",
    255: "Unknown",
}

# Ubiquiti nDPI / UniFi DPI (cat_id, app_id) -> application name mappings.
DPI_APPLICATIONS: Dict[Tuple[int, int], str] = {
    # Instant Messaging (0)
    (0, 1): "WhatsApp",
    (0, 2): "Facebook Messenger",
    (0, 4): "Telegram",
    (0, 5): "Signal",
    (0, 7): "Snapchat",
    (0, 14): "Discord",
    (0, 19): "Slack",
    (0, 26): "WeChat",
    # P2P (1)
    (1, 0): "BitTorrent",
    (1, 1): "BitTorrent",
    (1, 2): "uTorrent",
    # File Transfer (3)
    (3, 1): "FTP",
    (3, 2): "Dropbox",
    (3, 5): "Google Drive",
    (3, 6): "OneDrive",
    (3, 7): "iCloud",
    (3, 10): "Box",
    (3, 12): "WeTransfer",
    (3, 16): "Backblaze",
    (3, 20): "Synology",
    (3, 22): "SMB / CIFS",
    (3, 24): "SFTP / SCP",
    # Streaming Media (4)
    (4, 1): "YouTube",
    (4, 2): "Netflix",
    (4, 3): "Hulu",
    (4, 4): "Spotify",
    (4, 5): "Pandora",
    (4, 7): "Twitch",
    (4, 9): "Vimeo",
    (4, 10): "Apple Music",
    (4, 12): "Amazon Prime Video",
    (4, 14): "SoundCloud",
    (4, 19): "Plex",
    (4, 20): "Roku",
    (4, 25): "Disney+",
    (4, 26): "Apple TV+",
    (4, 28): "HBO Max",
    (4, 30): "Peacock",
    (4, 31): "Paramount+",
    (4, 34): "YouTube TV",
    (4, 40): "RTSP",
    # Mail & Collaboration (5)
    (5, 1): "SMTP",
    (5, 2): "IMAP",
    (5, 3): "POP3",
    (5, 4): "Gmail",
    (5, 5): "Microsoft Outlook",
    (5, 7): "Microsoft Exchange",
    (5, 10): "Zoom",
    (5, 12): "Microsoft Teams",
    (5, 14): "Webex",
    # Voice over IP (6)
    (6, 1): "SIP",
    (6, 2): "RTP",
    (6, 5): "FaceTime",
    (6, 7): "Skype",
    (6, 9): "Google Meet",
    # Database (7)
    (7, 1): "MySQL",
    (7, 2): "PostgreSQL",
    (7, 4): "Redis",
    (7, 5): "MongoDB",
    # Gaming (8)
    (8, 1): "Steam",
    (8, 2): "Xbox Live",
    (8, 3): "PlayStation Network",
    (8, 4): "Nintendo",
    (8, 6): "Epic Games",
    (8, 8): "Battle.net",
    (8, 10): "Roblox",
    (8, 12): "Riot Games",
    (8, 14): "Minecraft",
    # Network Management (9)
    (9, 1): "SNMP",
    (9, 2): "Syslog",
    (9, 4): "Ubiquiti",
    # Remote Access (10)
    (10, 1): "SSH",
    (10, 2): "RDP",
    (10, 3): "VNC",
    (10, 5): "TeamViewer",
    (10, 6): "AnyDesk",
    (10, 9): "Tailscale",
    # Proxies & Tunnels (11)
    (11, 1): "OpenVPN",
    (11, 2): "WireGuard",
    (11, 3): "IPsec",
    (11, 7): "Cloudflare WARP",
    # Web (13)
    (13, 0): "HTTP",
    (13, 1): "HTTPS / TLS",
    (13, 2): "HTTP",
    (13, 4): "Google",
    (13, 5): "Amazon",
    (13, 6): "Apple",
    (13, 7): "Microsoft",
    (13, 8): "Cloudflare",
    (13, 12): "QUIC / HTTP3",
    (13, 14): "Akamai",
    (13, 15): "Fastly",
    (13, 18): "GitHub",
    (13, 22): "Reddit",
    (13, 25): "Wikipedia",
    (13, 30): "Microsoft 365",
    (13, 31): "AWS",
    (13, 32): "Azure",
    (13, 34): "Google Cloud",
    (13, 38): "OpenAI / ChatGPT",
    # Security Update (14)
    (14, 1): "Windows Update",
    (14, 2): "Apple Software Update",
    (14, 4): "Ubuntu / APT",
    # Web IM (15)
    (15, 1): "WhatsApp Web",
    # Business (17)
    (17, 1): "Microsoft 365",
    (17, 3): "Salesforce",
    (17, 5): "Atlassian",
    # Network Protocols (18, 19, 20)
    (18, 1): "DNS",
    (18, 2): "DNS over HTTPS",
    (18, 4): "NTP",
    (18, 5): "DHCP",
    (18, 6): "ICMP",
    (19, 1): "mDNS",
    (19, 2): "SSDP",
    (20, 1): "NTP",
    (20, 2): "STUN",
    # Social Networks (24)
    (24, 1): "Facebook",
    (24, 2): "X / Twitter",
    (24, 3): "Instagram",
    (24, 4): "TikTok",
    (24, 5): "LinkedIn",
    (24, 6): "Pinterest",
}


def resolve_dpi_names(
    cat_id: Optional[int],
    app_id: Optional[int],
    raw_name: Optional[str] = None,
    raw_cat: Optional[str] = None,
    dynamic_apps: Optional[Dict[Tuple[int, int], str]] = None,
    dynamic_cats: Optional[Dict[int, str]] = None,
) -> Tuple[str, str]:
    """Resolves human-friendly (app_name, category_name) for UniFi DPI identifiers."""
    cat_name = (raw_cat or "").strip()
    if not cat_name and cat_id is not None:
        if dynamic_cats and cat_id in dynamic_cats:
            cat_name = dynamic_cats[cat_id]
        else:
            cat_name = DPI_CATEGORIES.get(cat_id, f"Category {cat_id}")
    if not cat_name:
        cat_name = "Other"

    app_name = (raw_name or "").strip()
    if not app_name and cat_id is not None and app_id is not None:
        if dynamic_apps and (cat_id, app_id) in dynamic_apps:
            app_name = dynamic_apps[(cat_id, app_id)]
        elif (cat_id, app_id) in DPI_APPLICATIONS:
            app_name = DPI_APPLICATIONS[(cat_id, app_id)]
    if not app_name and app_id is not None and dynamic_apps:
        # Check app_id-only fallback in dynamic map when category ID wasn't returned
        for (_, dyn_app_id), dyn_name in dynamic_apps.items():
            if dyn_app_id == app_id:
                app_name = dyn_name
                break
    if not app_name:
        if app_id is not None and cat_name != "Other":
            app_name = f"{cat_name} (#{app_id})"
        elif app_id is not None:
            app_name = f"App #{app_id}"
        else:
            app_name = cat_name

    return app_name, cat_name
