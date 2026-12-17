# Stellantis "2.0" apps (beta)
[← Back to README](../README.md)

- [Requirements](#requirements)
- [Features](#features)
- [Configuration](#configuration)
  - [Which app](#which-app)
  - [Vehicle PIN and SMS code](#vehicle-pin-and-sms-code)
- [Commands](#commands)
  - [WakeUp](#wakeup)
  - [Air conditioning Start/Stop](#air-conditioning-startstop)
  - [Charging start](#charging-start)
- [Last trip / last charge](#last-trip--last-charge)
- [Limits](#limits)
- [Errors](#errors)
  - [Stellantis refused the email or password](#stellantis-refused-the-email-or-password)
  - [The SMS could not be sent](#the-sms-could-not-be-sent)
  - [The SMS code or the PIN was refused](#the-sms-code-or-the-pin-was-refused)
  - [The vehicle did not accept the command](#the-vehicle-did-not-accept-the-command)
  - [Command status 300 - Timeout](#command-status-300---timeout)

| Peugeot                                 | Citroën                                 | Opel                              | Vauxhall                                  | Lancia                            | Jeep                          |
|-----------------------------------------|-----------------------------------------|-----------------------------------|-------------------------------------------|-----------------------------------|-------------------------------|
| ![MyPeugeot](../images/MyPeugeot.png)   | ![MyCitroen](../images/MyCitroen.png)   | ![MyOpel](../images/MyOpel.png)   | ![MyVauxhall](../images/MyVauxhall.png)   | ![Lancia](../images/Lancia.png)   | ![Jeep](../images/Jeep.png)   |

**The Stellantis "2.0" cloud (SSDP) is served by the [py-stellantis-ssdp](https://github.com/hass-uconnect/py-stellantis-ssdp) library (Apache-2.0), the same of the [hass-uconnect](https://github.com/hass-uconnect/hass-uconnect) integration. Thanks to [@blind-oracle](https://github.com/blind-oracle) and to [@lonkhuijzen](https://github.com/lonkhuijzen), who worked out the login and the remote commands on a real vehicle**

## Requirements
Get status:
- **Account of a Stellantis "2.0" app** (MyPeugeot 2.0, MyOpel 2.0, Jeep 2.0, ...), with the vehicle in it;

Send remote commands:
- Get status requirements;
- **Vehicle PIN** (the one the app asks for remote commands);
- **The phone number of the account**, which receives an SMS with an activation code once.

> Stellantis does not provide public api credentials, this integration uses the mobile apps api and login flow.

## Features
|                              | Electric | Hybrid | Thermic | Remote commands set up |
|------------------------------|:--------:|:------:|:-------:|:----------------------:|
| Get status                   |    ✔️    |   ✔️   |   ✔️    |                        |
| Last trip / last charge \*   |    ✔️    |   ✔️   |   ✔️    |                        |
| ABRP sync                    |    ✔️    |   ✔️   |         |                        |
| Doors lock/unlock            |    ✔️    |   ✔️   |   ✔️    |           ✔️           |
| Horn / Lights                |    ✔️    |   ✔️   |   ✔️    |           ✔️           |
| WakeUp                       |    ✔️    |   ✔️   |   ✔️    |           ✔️           |
| Air conditioning start/stop  |    ✔️    |   ✔️   |   ✔️    |           ✔️           |
| Charging start               |    ✔️    |   ✔️   |         |           ✔️           |

\* last charge for electric and hybrid vehicles only.

The status of these apps has the same layout as the one of the other PSA apps, so the same sensors are used: battery, range, fuel, mileage, speed, 12V battery, battery health and energy, charging state, doors, alarm, outside temperature, daylight, privacy, maintenance, position. **A sensor is created only when its section is in the status of the vehicle**: a vehicle that does not report the doors, for example, has no door sensors.

## Configuration
Choose the **"2.0" app** you use in the vehicle mobile app list (e.g. **MyOpel 2.0**, next to **MyOpel**), then enter email, password and (optional) vehicle PIN. With the PIN, the next step asks for the code Stellantis sends by SMS to set up the remote commands. Reauthentication and **Reconfigure** use the same form.

### Which app
Each brand has two apps: the "2.0" one only serves its newest models, the older one all the others.

| App            | Choose                | Models (as listed by the stores) |
|----------------|-----------------------|----------------------------------|
| MyPeugeot 2.0  | **MyPeugeot 2.0**     | 2008, 3008, 5008 (model year 2027) |
| MyCitroën 2.0  | **MyCitroen 2.0**     | Newest Citroën models            |
| MyOpel 2.0     | **MyOpel 2.0**        | Frontera, Grandland              |
| MyVauxhall 2.0 | **MyVauxhall 2.0**    | New Grandland Electric and newest models |
| MyLancia       | **MyLancia**          | Lancia vehicles with the newest telematic box |
| Jeep® 2.0      | **Jeep 2.0**          | New Compass                      |

If your vehicle is in the older app (MyPeugeot, MyOpel, ...), choose that one: see the [PSA](./PSA.md) page. An account that only uses an older app cannot log in here: Stellantis answers "User Requires Profile to Login".

### Vehicle PIN and SMS code
Remote commands use a soft token activated once with an SMS code and the vehicle PIN, as in the app. Leave the PIN empty, or the SMS code empty, for a read-only vehicle; to set them up later, or after changing the PIN, use **Reconfigure** (a new SMS is sent).

## Commands
Every command is confirmed by the vehicle: the **command status** sensor shows `Complete` once the vehicle has carried it out, `Timeout` if it did not answer in time, or `Failed` if it refused it.

| Command                     | Entity                                |
|-----------------------------|---------------------------------------|
| Doors lock / unlock         | Doors lock / Doors unlock buttons     |
| Horn                        | Horn button                           |
| Lights                      | Lights button                         |
| WakeUp                      | WakeUp button                         |
| Air conditioning start/stop | Preconditioning start / stop buttons  |
| Charging start              | Charge start button                   |

Lock, unlock, horn, lights and air conditioning were tested on a real vehicle (Jeep Compass MY2026) by the library contributors; the others were not tested yet.

### WakeUp
Asks the vehicle to send a fresh status to the cloud. As for the other brands it is limited to 6 per 20 minutes: too many wakeups drain the 12V battery.

### Air conditioning Start/Stop
Starts or stops the climate preconditioning now, with the settings of the app.

### Charging start
Starts charging now. Available when the vehicle is plugged in and not charging.

## Last trip / last charge
The **last trip** is read from the trips history of the cloud, at start up and each time the engine stops: distance, duration, average speed and, for electric vehicles, consumption.

The **last charge** works as for the other brands: it is built when the integration sees a charge start and end.

## Limits
- **No live updates**: the cloud is polled every 5 minutes by default (configurable with the refresh interval entity) and only holds the last status the vehicle sent;
- **Tested on one brand only**: the library was used with a real Jeep account; the other brands share the same login and cloud but were not tested yet, please report what works on your vehicle;
- **Charge limit and charging schedule** are not supported yet;
- **Unofficial api**: Stellantis can change it at any time.

## Errors
<ins>Before any issue request, please check the integration log and the [diagnostics](https://www.home-assistant.io/integrations/diagnostics/), and look for solution below</ins>.

### Stellantis refused the email or password
The credentials are wrong, or the account does not use a "2.0" app ("User Requires Profile to Login" in the log): check them by signing in the "2.0" app, or choose the older app of the brand.

### The SMS could not be sent
The phone number of the account could not receive the activation code. Leave the code empty to go on without remote commands, and try again later with **Reconfigure**.

### The SMS code or the PIN was refused
The code is wrong or expired, or the PIN is not the one of the vehicle. Use **Reconfigure** to receive a new SMS.

### The vehicle did not accept the command
The command was refused before reaching the vehicle; the reason is shown after the message: most often the remote commands are not set up, or the PIN changed (use **Reconfigure**).

### Command status 300 - Timeout
The cloud accepted the command but the vehicle did not confirm it in time, usually because it is offline (no coverage, deep sleep). The vehicle may still carry it out later: check its state at the next refresh.
