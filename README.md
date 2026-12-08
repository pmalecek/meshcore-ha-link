# meshcore-ha-link

<img src="assets/icon.svg" alt="" width="96" align="right">

Komprimovaný, spolehlivý request/response kanál mezi dvěma (a více) Home Assistanty přes **MeshCore DM**. Funguje i bez internetu. Je to vrstva nad integrací [meshcore-ha](https://github.com/meshcore-dev/meshcore-ha): nevyžaduje žádnou úpravu firmwaru.

```
HA (A) ── meshcore-ha ── Companion A ~~~ LoRa (přímo / 1 hop) ~~~ Companion B ── meshcore-ha ── HA (B)
   └── meshcore_ha_link ◄────────── komprimované DM fragmenty ──────────► meshcore_ha_link ──┘
```

Obě strany mají **stejnou** integraci. Komunikace je symetrická: každá strana se může ptát i odpovídat.

## Instalace

1. Na obou HA musí běžet integrace **MeshCore** (meshcore-ha) a companiony se musí znát jako kontakty.
2. Nainstalujte integraci:
   - **HACS:** HACS → ⋮ → *Custom repositories* → `https://github.com/pmalecek/meshcore-ha-link`, typ *Integration*. HACS umí jen **veřejné** repozitáře.
   - **Ručně:** zkopírujte `custom_components/meshcore_ha_link` do `/config/custom_components/`.

   Vyžaduje Home Assistant **2025.6** nebo novější.
3. Restartujte HA a přidejte integraci **MeshCore HA Link** (Nastavení → Zařízení a služby → Přidat integraci).

Pro záložní ovládání při výpadku internetu doporučuji připojit companion k HA **přes USB** (WiFi companion je bez routeru odpojen) a mít HA i companion na UPS.

## Nastavení (vše v průvodci)

### 1. Integrace

Vyberete MeshCore companion (pokud jich máte v HA víc). Ve sbalené sekci **Pokročilé (rádio)** jsou:

| Volba | Výchozí | Popis |
|---|---|---|
| Čekat na MeshCore ACK | ano | Každá DM čeká na doručenku; nepotvrzené se hned opakují. Vypněte, pokud vaše meshcore-ha neposílá `meshcore_delivery_update` |
| Max. délka DM | 140 | Délka textu jedné DM (max. 160). Specifikace MeshCore uvádí 133 znaků, 140 je ověřeno v praxi. Pokud delší přenosy selhávají, snižte |
| Timeout ACK | 30 s | Jak dlouho čekat na doručenku jedné DM |

Později je změníte přes **Konfigurovat**.

### 2. Peery a párování

Každý companion na druhé straně je samostatný **peer** (pod-záznam integrace) s vlastními oprávněními.

**Párování jedním klikem (doporučeno)**

1. Na HA **A** otevřete integraci a klikněte na **Přidat peera**.
2. Vyberte companion **B** ze seznamu, zvolte výchozí oprávnění a nechte zapnuté **Spárovat automaticky**.
3. Projděte krok s oprávněními a uložte. A vygeneruje sdílené tajemství a pošle B žádost o spárování.
4. Na HA **B** se v **Nastavení → Opravy** objeví „*A* chce spárovat MeshCore HA Link“. Klikněte na ni, zvolte **Schválit** a vyberte, co smí A dělat na B.
5. B pošle potvrzení a A se u něj přidá jako peer. A dostane oznámení „spárováno“. Od teď jsou všechny zprávy mezi nimi podepsané (HMAC).

Párování je obousměrné: po schválení je A peerem na B a B peerem na A, každý s oprávněními, která nastavil jeho vlastník. Tajemství se přenáší v DM, kterou šifruje MeshCore end-to-end.

Stav párování vidíte u peera v ⋮ → **Upravit oprávnění** (čeká / spárováno / odmítnuto). Nové párování (třeba po odmítnutí, nebo kvůli výměně tajemství) spustíte akcí `meshcore_ha_link.pair` s `peer: <název>`. Žádost se automaticky zopakuje i po restartu HA, dokud čeká.

**Ruční nastavení:** vypněte „Spárovat automaticky“. Peera pak musíte přidat na obou stranách. Sdílené tajemství je volitelné, ale musí být na obou stranách stejné.

**Výběr companionu:** seznam nabízí kontakty z MeshCore integrace (companiony nahoře, s počtem hopů) a uzly, které vám nedávno psaly DM. Pokud tam companion není, napište jeho veřejný klíč (min. 12 hex znaků).

**Výchozí oprávnění** (jen předvyplní další krok):
- *Jen čtení*: vidí stavy, nic neovládá.
- *Nouzové ovládání*: čtení, `homeassistant.restart` a `reload_all`. V dalším kroku přidáte entity, třeba zásuvku routeru.
- *Plný přístup*: důvěryhodný server.
- *Vlastní*: vše vypnuto.

**Oprávnění:**

| Pole | Význam |
|---|---|
| Název | Pod tímto jménem lze peera použít ve službách (`peer: Chata`) |
| Číst všechny entity / Číst jen tyto entity | Co smí peer číst. Ovládané entity jsou čitelné vždy |
| Ovládat tyto entity | Peer smí volat služby jen s cílem na tyto entity (např. `switch.turn_off` na `switch.router`). Cíle přes oblast nebo zařízení se odmítnou |
| Povolené služby | Služby povolené na libovolném cíli (např. `homeassistant.restart`). Fungují i vzory jako `script.*` |
| Textové příkazy | `!status`, `!on …` z běžné MeshCore aplikace |
| *Pokročilé:* Plný přístup | Jakákoli služba na čemkoli |
| *Pokročilé:* Šablony | `render_template` (čte cokoli v HA) |
| *Pokročilé:* Sdílené tajemství | Při párování se vyplní samo. Neměňte ho |

Oprávnění později upravíte u peera přes ⋮ → **Upravit oprávnění**. Smazáním peera se okamžitě odebere přístup.

**Neznámý uzel:** od companionu, který není peer, se přijímá jen žádost o spárování (max. 4 DM). Jiná data se odmítnou a HA zobrazí oznámení.

Konfigurace z verze 0.1 se při prvním startu převede automaticky: každý povolený peer se stane pod-záznamem s původními oprávněními.

## Služby

### `meshcore_ha_link.request`: dotaz s odpovědí

```yaml
action: meshcore_ha_link.request
data:
  peer: Chata            # název peera nebo jeho klíč (12 hex)
  op: get_state
  args:
    entity_id: sensor.teplota_venku
response_variable: odpoved
```

`odpoved.result` obsahuje výsledek. Při chybě (zamítnuto, timeout) služba vyhodí chybu.

### `meshcore_ha_link.send`: jednosměrná data

```yaml
action: meshcore_ha_link.send
data:
  peer: "def456abc012"
  data: {event: vypadek_proudu, baterie: 87}
```

Na druhé straně vznikne událost **`meshcore_ha_link_message`** s `peer`, `peer_name` a `data`:

```yaml
triggers:
  - trigger: event
    event_type: meshcore_ha_link_message
    event_data:
      peer: "abc123def456"
```

### `meshcore_ha_link.status`

Vrátí stav a statistiky (počty rámců, opakování, aktivní přenosy).

### `meshcore_ha_link.pair`

Vygeneruje pro peera nové sdílené tajemství a pošle mu žádost o spárování.

## Operace (`op`)

| op | args | výsledek |
|---|---|---|
| `ping` | – | `{pong, ts}` |
| `info` | – | verze HA, dostupnost internetu, počet entit, stav linky, vaše oprávnění |
| `get_state` | `entity_id`, `attrs` (výchozí true) | stav entity |
| `get_states` | `pattern` (glob, výchozí `*`), `attrs` (výchozí false) | bez atributů kompaktně `{entity_id: stav}` |
| `call_service` | `domain`, `service`, `data`, `target`, `return_response` | `{done: true}` nebo odpověď služby |
| `render_template` | `template` | text (jen když jsou šablony povolené) |
| `list_services` | – | co smí protistrana volat (služby a ovládané entity) |
| `ops` | – | seznam operací |

Příklad: restart routeru přes chytrou zásuvku na vzdáleném HA:

```yaml
action: meshcore_ha_link.request
data:
  peer: Chata
  op: call_service
  args:
    domain: switch
    service: turn_off
    target: {entity_id: switch.router}
```

`homeassistant.restart`, `homeassistant.stop` a `hassio.host_reboot` se provedou se zpožděním 45 s, aby stihla odejít odpověď.

## Textové příkazy (z telefonu)

Pošlete DM na companion u HA z companionu, který je přidaný jako peer a má zapnuté textové příkazy:

| příkaz | akce |
|---|---|
| `!ping` | `pong` |
| `!status` | stav HA, internet OK/DOWN, počet entit, aktivní přenosy |
| `!state sensor.teplota` | hodnota entity |
| `!on` / `!off` / `!toggle switch.router` | přepnutí (entita musí být v *Ovládat tyto entity*) |
| `!call domena.sluzba [entita]` | zavolání služby |
| `!restart` | restart HA za 20 s (pokud má peer povolen `homeassistant.restart`) |

Textové příkazy nemají HMAC: chrání je jen seznam peerů (DM v MeshCore jsou šifrované a vázané na klíč odesílatele). Pokud je u peera nepotřebujete, vypněte je.

## Bezpečnost

- Provoz od companionů, které nejsou přidané jako peer, se zahazuje (a zobrazí se oznámení).
- Každý peer má vlastní oprávnění. Výchozí předvolba je jen pro čtení; ovládání je omezené na vybrané entity a služby.
- Každá zpráva nese časovou značku a nonce. Zprávy starší než 15 minut nebo opakované (replay) se odmítnou. **Hodiny obou serverů se smí rozcházet nejvýš o 15 minut** (HA bez internetu běží na RTC, to stačí).
- Sdílené tajemství (pro každého peera zvlášť, při párování automaticky) přidává HMAC-SHA256 podpis. Ochrání vás i v případě, že někdo získá companion s klíčem.
- Od neznámých uzlů se přijímá jen malá žádost o spárování. Schválit ji musí člověk v Opravách.

## Jak to funguje (protokol)

1. Zpráva (JSON obálka `req`/`res`/`msg`) se zkomprimuje zlibem (pokud to pomůže) a volitelně podepíše HMAC.
2. Výsledný blob se rozdělí na fragmenty. Každý fragment je jedna DM: `#~` + Base85 binárního rámce.
3. Hlavička datového rámce má 6 B (verze/typ, ID přenosu, index/počet; první fragment navíc CRC32 celku). Při 140 znacích nese jedna DM ~100 B dat.
4. Každá DM čeká na MeshCore doručenku. Nepotvrzené DM se hned zopakují (2×).
5. Příjemce po posledním fragmentu (nebo po 20 s ticha) pošle **STATUS**: buď *complete*, nebo seznam chybějících fragmentů. Dovysílají se jen chybějící.
6. Po složení se ověří CRC32 (a HMAC), dekomprimuje a doručí aplikaci. Odpověď jde stejnou cestou zpět.

Podrobná specifikace rámců je v hlavičce `protocol.py`. Jádro (`protocol.py`, `link.py`) nemá závislost na HA, takže jde snadno přenést (např. do PHP).

Orientační objem: kompaktní `get_states` se 150 senzory (~25 kB JSON) se zkomprimuje do ~24 DM. Při reálných sekundových RTT to jsou **jednotky minut**. Cílené dotazy (`get_state`, `pattern`) se vejdou do 1–3 DM.

## Známá omezení

- Datové DM (`#~…`) se zobrazují i v historii zpráv a logbooku integrace MeshCore.
- Pokud zamrzne HA, nefunguje ani linka. Pro ovládání samotného hostitele by byl potřeba samostatný démon.
- Obě strany musí mít stejnou verzi protokolu (`VERSION` v `protocol.py`).

## Testy

```bash
python3 tests/sim_test.py                       # protokol přes ztrátové "rádio" (bez HA)
pip install pytest-homeassistant-custom-component
pytest                                          # integrace proti skutečnému HA core
```

## Licence

MIT, viz [LICENSE](LICENSE).
