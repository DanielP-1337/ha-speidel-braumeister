# Braumeister with touchscreen controller V2

Home Assistant reads the display and kettle temperature directly over local HTTPS without a MySpeidel Plus subscription. You can add the controller alongside a classic Braumeister.

The hardware tested was a 20 L Braumeister retrofitted with Speidel’s upgrade set, **Update Set - Steuerung BM20**, part **00092**. The set includes the **Braumeistersteuerung V2**. The controller ran firmware **2.0.4-rc.0**. Factory-installed V2 controllers still need hardware verification. [Speidel product page](https://shop.speidels-braumeister.de/de/zubehoer/ersatzteile-braumeister/update-set-steuerung-bm20).

## Connect the controller

1. On the controller, open **Settings → MySpeidel → Local remote access**. Set a local device password and enable local access. The controller displays its HTTPS address, typically on port 8443. The firmware tested here turns off MySpeidel while local remote access is active.
2. In Home Assistant, open **Settings → Devices & services → Add integration → Speidel Braumeister**. Select **Braumeister with touchscreen controller V2 (also sold as an upgrade set)**. Enter the address shown on the controller and give it a distinct name.
3. Check the displayed SHA-256 certificate fingerprint and enter the local device password. The controller allows one local web session at a time. If its own web interface already has a session, select **Sign out** there and retry in Home Assistant.

The controller’s device page lists its display image and kettle temperature. Add either entity to a dashboard. The default polling interval is 10 seconds.

For the cloud endpoints observed on this controller and the limits of an AdGuard Home DNS rewrite, see [MySpeidel cloud traffic](#myspeidel-cloud-traffic).

## Temperature source

Two authenticated `GET /status` responses from the tested BM20 contained exactly four fields (`control`, `expiresIn`, `height`, and `width`). The sensor reads the temperature digits from the header of the 800 × 480 image returned by `/frame`. On the physical controller, the display and the Home Assistant sensor both showed **21.4 °C** in **Settings** and on the **Start menu**. Regression tests use display samples at **21.4, 21.5, 21.6, and 23.4 °C**. If the digits are too ambiguous to read, the sensor reports **unknown**.

## Add the live dashboard card

1. In Home Assistant's dashboard resources, add `/speidel_braumeister/upgrade-kit-display.js?v=1` as a **JavaScript module**. The resource is served by Home Assistant.
2. On the controller's device page, copy the entity ID of its **Display** image. Add a **Manual** card to your dashboard and replace the example entity ID with yours.

```yaml
type: custom:speidel-kit-display
entity: image.braumeister_v2_display
title: Braumeister V2
```

Click, tap, drag, or scroll directly on the live image. A locked controller shows its own unlock slider. Enable remote control on the controller (**Bedienen erlauben** in German) to send input. A user with read-only entity access can view the display. **Pause** releases the dashboard's live view. When the last viewer leaves, Home Assistant releases the shared device session.

## MySpeidel cloud traffic

On December 7, 2026, the BM20 retrofit running firmware `2.0.4-rc.0` joined the password-protected management Wi-Fi network of a Hak5 WiFi Pineapple TETRA and obtained its network settings through DHCP. The operator reconnected MySpeidel and confirmed a manual recipe sync on the controller during the LAN capture. In an earlier Ethernet uplink capture, the operator also observed recipes download after turning automatic sync back on.

All eight DNS queries from the controller went to the resolver shown in its DHCP settings, the TETRA's LAN gateway, over UDP port 53. The gateway answered all eight. Two queries looked up Speidel hosts. The other six were three pairs of A and AAAA queries for `pool.ntp.org`. Resolver selection under a different DHCP configuration and fallback behavior remain open.

| Capture | Frames | Observation |
| --- | --- | --- |
| TETRA LAN (`br-lan`) | 40–41 | The controller requested an A record for `api.cloud.myspeidel.com`. The DNS reply followed two CNAMEs, `www.k8s-prod.myspeidel-hosting.de` and `ext-79-99-80-220.k8s-prod.myspeidel-hosting.de`, to `79.99.80.220`. |
| TETRA LAN | 42, 45 | The controller opened a TCP connection to `79.99.80.220:443`. Its TLS ClientHello named `api.cloud.myspeidel.com` in the Server Name Indication (SNI) extension. |
| TETRA LAN | 68–69 | The controller requested an A record for `mqtt.cloud.myspeidel.com`. The gateway returned `79.99.80.222`. |
| Notebook Ethernet uplink | 121 | The controller sent `mqtt.cloud.myspeidel.com` as SNI in its TLS ClientHello to `79.99.80.222:8883`. |

The LAN capture contained 369 frames and covered ports 53 and 443. The separate uplink capture contained 408 frames and covered ports 53, 443, 853, and 8883. It saw traffic on both cloud connections and zero DNS packets from the controller. A reverse lookup of `79.99.80.220` also returned the final CNAME target. Shared Kubernetes infrastructure with the classic model remains unverified. The encrypted traffic leaves the HTTPS paths, MQTT topics, and the transport used for any individual recipe undetermined. MySpeidel Plus was outside the scope of this test.

### Compatibility with the classic bridge

The classic bridge accepts plain HTTP requests for `api2.myspeidel.com` on port 80, including status messages at `POST /braumeister/connect`. Both upstream `0.7.0` and the tested `0.5.1-beta.16` implement this device protocol. [Bridge implementation](../braumeister_bridge/app/bridge.py)

In a separate check from the notebook, AdGuard Home returned the Home Assistant host for the classic name, while the TETRA returned `79.99.80.214`. Both resolvers returned the public V2 addresses listed above. The Home Assistant host accepted TCP connections on port 80 and refused them on ports 443 and 8883.

An AdGuard Home rewrite alone cannot connect this V2 to the classic bridge. A rewrite changes the destination IP address. The controller would still initiate TLS on ports 443 and 8883. Supporting that traffic would require compatible services for the V2 cloud API and MQTT. For this retrofit, Home Assistant can read the display and temperature through the controller's local HTTPS interface on port 8443. The same interface supports [adding one recipe](upgrade-kit-recipes.md).
