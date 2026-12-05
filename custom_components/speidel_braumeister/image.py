"""The kit's display entity also scopes dashboard viewing and control permissions."""
from homeassistant.components.image import ImageEntity
from homeassistant.core import callback
from homeassistant.helpers.entity import DeviceInfo

from .const import DOMAIN
from .kit_client import KitError
from .kit_remote import frame_mime


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([KitScreenImage(hass, entry)])


class KitScreenImage(ImageEntity):
    _attr_has_entity_name = True
    _attr_name = "Display"
    _attr_icon = "mdi:gesture-tap"

    def __init__(self, hass, entry):
        super().__init__(hass, verify_ssl=True)
        self.coordinator = entry.runtime_data
        machine = self.coordinator.machine_uuid
        self._attr_unique_id = f"{machine}_display"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, machine)}, name=entry.title,
                                            manufacturer="Speidel", model="Braumeister Upgrade-Kit",
                                            configuration_url=entry.data["address"])
        self._attr_image_last_updated = self.coordinator.frame_updated_at

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self._refresh))

    @callback
    def _refresh(self):
        self._attr_available = self.coordinator.last_update_success
        self._attr_image_last_updated = self.coordinator.frame_updated_at
        self.async_write_ha_state()

    async def async_image(self):
        try:
            data, _ = await self.coordinator.client.frame(None)
            if data:
                self._attr_content_type = frame_mime(data)
            return data
        except KitError:
            return None
