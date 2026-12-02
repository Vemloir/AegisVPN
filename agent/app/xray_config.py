"""Copy the routing sections an overlay can change, without cloning subscribers."""


def copy_routing_config(config: dict) -> dict:
    """Copy list/dict containers, not their entries. Overlays replace entries.

    Inbounds, client records and other untouched settings are shared. An
    overlay changing a nested value must replace its owning entry, never edit
    a shared object. This also leaves a usable pre-change config for rollback.
    """
    result = config.copy()
    if "outbounds" in config:
        result["outbounds"] = config["outbounds"].copy()
    if isinstance(routing := config.get("routing"), dict):
        result["routing"] = dict(routing)
        if "rules" in routing:
            result["routing"]["rules"] = routing["rules"].copy()
    return result
