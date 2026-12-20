The udev rule is generated from the config by `dx8-offload regen-udev` (so the vendor:product
filter comes from the config, not from a guess). See lib/dx8offload/copier.py render_udev().
When [vbus] enabled = true the rule still sets UDISKS_IGNORE / UDISKS_AUTO=0 but does not
start dx8-offload@.service; the scan timer owns offload inside the VBUS window.
