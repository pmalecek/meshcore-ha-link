"""Constants for meshcore-ha-link."""

DOMAIN = "meshcore_ha_link"
MESHCORE_DOMAIN = "meshcore"

EVENT_MESHCORE_MESSAGE = "meshcore_message"
EVENT_MESHCORE_DELIVERY = "meshcore_delivery_update"
EVENT_LINK_MESSAGE = f"{DOMAIN}_message"

SUBENTRY_PEER = "peer"

# --- main entry (options) -------------------------------------------------
CONF_MESHCORE_ENTRY = "meshcore_entry"
CONF_ADVANCED = "advanced"  # form section
CONF_WAIT_FOR_ACK = "wait_for_ack"
CONF_MAX_CHARS = "max_chars"
CONF_ACK_TIMEOUT = "ack_timeout"

ANY_ENTRY = "any"

ENTRY_DEFAULTS = {
    CONF_MESHCORE_ENTRY: ANY_ENTRY,
    CONF_WAIT_FOR_ACK: True,
    CONF_MAX_CHARS: 140,
    CONF_ACK_TIMEOUT: 30,
}
# upper bound for one DM text (spec says 133 chars, 140 verified in practice)
MESHCORE_MAX_TEXT = 160

ADVANCED_KEYS = (CONF_WAIT_FOR_ACK, CONF_MAX_CHARS, CONF_ACK_TIMEOUT)

# --- peer subentry (data) -------------------------------------------------
CONF_PEER_KEY = "peer_key"
CONF_NAME = "name"
CONF_PRESET = "preset"
CONF_READ_ALL = "read_all"
CONF_READ_ENTITIES = "read_entities"
CONF_READ_PATTERNS = "read_patterns"  # legacy (v0.1 migration), not in UI
CONF_CONTROL_ENTITIES = "control_entities"
CONF_EXTRA_SERVICES = "extra_services"
CONF_CONTROL_ALL = "control_all"
CONF_ALLOW_TEMPLATES = "allow_templates"
CONF_TEXT_COMMANDS = "text_commands"
CONF_SHARED_SECRET = "shared_secret"
CONF_PAIR = "pair"  # flow checkbox only
CONF_PAIR_STATUS = "pair_status"
CONF_PAIR_ID = "pair_id"

PAIR_PENDING = "pending"
PAIR_PAIRED = "paired"
PAIR_REJECTED = "rejected"

PRESET_READ_ONLY = "read_only"
PRESET_EMERGENCY = "emergency"
PRESET_FULL = "full"
PRESET_CUSTOM = "custom"

PEER_DEFAULTS = {
    CONF_READ_ALL: False,
    CONF_READ_ENTITIES: [],
    CONF_READ_PATTERNS: [],
    CONF_CONTROL_ENTITIES: [],
    CONF_EXTRA_SERVICES: [],
    CONF_CONTROL_ALL: False,
    CONF_ALLOW_TEMPLATES: False,
    CONF_TEXT_COMMANDS: True,
    CONF_SHARED_SECRET: "",
    CONF_PAIR_STATUS: None,
    CONF_PAIR_ID: None,
}

PRESETS = {
    PRESET_READ_ONLY: {CONF_READ_ALL: True},
    PRESET_EMERGENCY: {
        CONF_READ_ALL: True,
        CONF_EXTRA_SERVICES: ["homeassistant.restart", "homeassistant.reload_all"],
    },
    PRESET_FULL: {CONF_READ_ALL: True, CONF_CONTROL_ALL: True, CONF_ALLOW_TEMPLATES: True},
    PRESET_CUSTOM: {},
}

# old v0.1 option keys (migration)
LEGACY_ALLOWED_PEERS = "allowed_peers"
LEGACY_ALLOWED_SERVICES = "allowed_services"

SERVICE_REQUEST = "request"
SERVICE_SEND = "send"
SERVICE_STATUS = "status"
SERVICE_PAIR = "pair"

ISSUE_PAIR_PREFIX = "pair_request_"
MAX_PENDING_PAIR_REQUESTS = 5
PAIR_RESEND_S = 600

PEER_PREFIX_LEN = 12

NODE_TYPES = {1: "klient", 2: "repeater", 3: "room server", 4: "senzor"}
