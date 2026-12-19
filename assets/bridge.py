#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import signal
import paho.mqtt.client as mqtt
import subprocess
import time
import re
import configparser as ConfigParser
import threading
import os
import functools
import traceback

# Default configuration
config = {
    'mqtt': {
        'broker': 'localhost',
        'port': 1883,
        'prefix': 'media',
        'user': os.environ.get('MQTT_USER'),
        'password': os.environ.get('MQTT_PASSWORD'),
    },
    'cec': {
        'enabled': 0,
        'port': 'RPI',
        'devices': '0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15',
        # 1 = log libcec debug messages and every power poll
        'debug': 0,
    }
}

# Config keys whose values must not be logged
SECRET_KEYS = ('user', 'password')


def mqtt_on_connect(client, userdata, flags, reason_code, properties):
    """@type client: paho.mqtt.client """

    global mqtt_connected_at, published_tv_power
    print("MQTT: connection returned result: " + str(reason_code))

    # Subscribe to CEC commands, and to our own TV state topic: the broker
    # sends its retained value, so we know what consumers last saw and only
    # publish real changes (each message toggles the amp in Node-RED)
    published_tv_power = None
    mqtt_connected_at = time.time()
    if int(config['cec']['enabled']) == 1:
        client.subscribe([
            (config['mqtt']['prefix'] + '/cec/cmd', 0),
            (config['mqtt']['prefix'] + '/cec/+/cmd', 0),
            (config['mqtt']['prefix'] + '/cec/tx', 0),
            (tv_state_topic(), 0)
        ])


def mqtt_on_disconnect(client, userdata, flags, reason_code, properties):
    global mqtt_connected_at
    mqtt_connected_at = None
    print("MQTT: disconnected: " + str(reason_code))


def mqtt_on_message(client, userdata, message):
    """@type client: paho.mqtt.client """

    try:
        if message.topic == tv_state_topic():
            # Our own TV state, retained by the broker (or echoed back)
            global published_tv_power
            published_tv_power = message.payload.decode()
            return

        # Retained messages are replayed by the broker on every (re)connect:
        # acting on them would e.g. switch the TV off whenever the bridge
        # restarts. Only act on commands sent while we are connected.
        if message.retain:
            print("MQTT: ignoring retained command: %s (%s)" %
                  (message.topic, message.payload))
            return

        # Decode topic
        cmd = message.topic.replace(config['mqtt']['prefix'], '').strip('/')
        print("MQTT: command received: %s (%s)" % (cmd, message.payload))

        split = cmd.split('/')

        if split[0] == 'cec':

            if split[1] == 'tx':
                commands = message.payload.decode().split(',')
                for command in commands:
                    print(" Sending raw: %s" % command)
                    cec_send(command)
                return

            if split[2] == 'cmd':

                action = message.payload.decode()

                # The TV (0) reports its own power state (36 / 84 / poll):
                # publishing here too would announce it twice, or wrongly
                # if the TV ignores the command
                if action == 'on':
                    # Not supported on my TV
                    id = int(split[1])
                    cec_send('44:6D', id=id)
                    if id != 0:
                        mqtt_send(config['mqtt']['prefix'] +
                                  '/cec/' + str(id), 'on', True)
                    return

                if action == 'off':
                    id = int(split[1])
                    cec_send('44:6C', id=id)
                    if id != 0:
                        mqtt_send(config['mqtt']['prefix'] +
                                  '/cec/' + str(id), 'off', True)
                    return

                if action == '':
                    # Empty payload = someone clearing a retained message
                    return

                raise Exception("Unknown command (%s)" % action)

    except Exception as e:
        print("MQTT: Error during processing of MQQT message: ",
              message.topic, message.payload, str(e))


def mqtt_send(topic, value, retain=False):
    if mqtt_client is None:
        # CEC reports arrive while the adapter is opened, before MQTT is set up
        print("MQTT: not set up yet, dropping %s = %s" % (topic, value))
        return False
    return mqtt_client.publish(topic, value, retain=retain).rc == \
        mqtt.MQTT_ERR_SUCCESS


def cec_callback(func):
    """Never let an exception escape into libcec.

    libcec's python glue does not clear an exception raised by a callback.
    On Python 3.13 that leaves every later callback (key presses, commands,
    logs) failing silently, so the bridge stops publishing anything.
    """
    @functools.wraps(func)
    def wrapper(*args):
        try:
            return func(*args)
        except Exception:
            print("ERROR: exception in CEC callback %s:" % func.__name__)
            traceback.print_exc()
            return 0
    return wrapper


@cec_callback
def cec_on_keypress(key, duration):
    print("CEC_KEYPRESS: " + str(key) + ", " + str(duration))

    if (duration == 0):
        # This is a keypress down
        handle_key_press(key)

    return 0


@cec_callback
def cec_command_callback(cmd):
    # Power status replies to our 30 s poll would flood the log
    if debug_enabled() or not re.search('>> 0[0-9a-f]:90:', cmd):
        print("CEC_RX: " + str(cmd))

    # Report Power Status
    # TV (0) -> Broadcast (F): standby (36)
    m = re.search('>> ([0-9a-f])[0-9a-f]:36', cmd)
    if m:
        if int(m.group(1), 16) == 0:
            handle_tv_power(False, 'standby broadcast (36)')
        else:
            handle_power_report(int(m.group(1), 16), 'off')

    # TV (0) -> Broadcast (F): report physical address (84)
    m = re.search('>> ([0-9a-f])[0-9a-f]:84', cmd)
    if m:
        if int(m.group(1), 16) == 0:
            handle_tv_power(True, 'physical address broadcast (84)')
        else:
            handle_power_report(int(m.group(1), 16), 'on')

    # TV (0) -> us: report power status (90), reply to our periodic poll.
    # Catches power changes whose broadcast we missed (e.g. while the bridge
    # was restarting, or a TV that goes to standby without broadcasting 36)
    m = re.search('>> 0[0-9a-f]:90:0([0-3])', cmd)
    if m:
        handle_tv_power_reply(m.group(1))

    return 0


@cec_callback
def cec_alert_callback(alert, param):
    print("CEC_ALERT: " + str(alert) + ", " + str(param))


@cec_callback
def cec_on_message(level, time, message):
    if level == cec.CEC_LOG_ERROR:
        print("CEC_LOG_ERROR: %s" % message)

    if level == cec.CEC_LOG_WARNING:
        print("CEC_LOG_WARNING: %s" % message)

    if level == cec.CEC_LOG_NOTICE:
        print("CEC_LOG_NOTICE: %s" % message)

    if level == cec.CEC_LOG_DEBUG and debug_enabled():
        print("CEC_LOG_DEBUG: %s" % message)

    if level == cec.CEC_LOG_TRAFFIC:

        # m = re.search('>> ([0-9a-f:]+)', message)
        # if m:
        #   print("CEC RX: %s" % m.group(1))

        m = re.search('<< ([0-9a-f:]+)', message)
        if m and (debug_enabled() or m.group(1) != '50:8f'):
            print("CEC_TX: %s" % m.group(1))

    return 0


def cec_send(cmd, id=None):
    if id is None:
        cec_client.Transmit(cec_client.CommandFromString(cmd))
    else:
        cec_client.Transmit(cec_client.CommandFromString(
            '5%s:%s' % (hex(id)[2:], cmd)))


def cec_announce_system_audio():
    """Tell the TV that the audio system is present and System Audio is on.

    Must not be called from a libcec callback, use announce_request instead.
    """
    global last_announce
    last_announce = time.time()
    print("CEC: announcing system audio mode on")
    # Set System Audio Mode = On (broadcast)
    cec_send("5F:72:01")
    # System Audio Mode Status = On (to TV)
    cec_send("50:7E:01")


def translate_key(key):
    localKey = None

    if key == 65:
        localKey = "volumeup"
    elif key == 66:
        localKey = "volumedown"
    elif key == 67:
        localKey = "volumemute"

    return localKey


def handle_key_press(key):
    remoteKey = translate_key(key)

    if remoteKey == None:
        return

    print("MQTT: Sending key press " + remoteKey + " to MQTT")
    mqtt_send(config['mqtt']['prefix'] + '/cec/' + remoteKey, 'on', True)


def handle_power_report(device_id, power):
    # TODO: Filter out only monitored devices
    print("MQTT: Sending power state of " +
          str(device_id) + " " + power + " to MQTT")
    mqtt_send(config['mqtt']['prefix'] + '/cec/' + str(device_id), power, True)


def debug_enabled():
    return int(config['cec']['debug']) == 1


def tv_state_topic():
    return config['mqtt']['prefix'] + '/cec/0'


def handle_tv_power(on, source):
    """Track TV power state. Publishing happens in publish_tv_power()."""
    global tv_power_on
    if on != tv_power_on:
        print("CEC: TV power %s -> %s, from %s" % (
            {None: 'unknown', True: 'on', False: 'off'}[tv_power_on],
            'on' if on else 'off', source))
    if on and not tv_power_on:
        # TV came out of standby: re-announce the sound system
        announce_request.set()
    tv_power_on = on


def handle_tv_power_reply(status):
    """Handle a 90 reply: 00 = on, 01 = standby, 02 = standby -> on,
    03 = on -> standby.

    02 alone is not trusted: the Philips TV reports it for ~60-90 s during
    background wakes (no 84, no ARC handshake) and then goes back to 01.
    A real power-on follows up with 84 and/or 00.
    """
    global last_power_reply
    if status != last_power_reply:
        print("CEC: TV power status reply 90:0%s (was %s)" % (
            status, '90:0' + last_power_reply if last_power_reply else 'unknown'))
        last_power_reply = status
    if status == '2':
        return
    handle_tv_power(status == '0', 'power status reply (90:0%s)' % status)


def publish_tv_power():
    """Publish the TV power state if it differs from what the broker has.

    Called from the main loop. Waits a moment after connecting, so the
    broker's retained value has arrived and a restart publishes nothing.
    """
    global published_tv_power
    if tv_power_on is None or mqtt_connected_at is None or \
            time.time() - mqtt_connected_at < MQTT_SETTLE_TIME:
        return
    state = 'on' if tv_power_on else 'off'
    if state == published_tv_power:
        return
    print("MQTT: Sending power state of 0 " + state + " to MQTT")
    if mqtt_send(tv_state_topic(), state, True):
        published_tv_power = state


def handle_key_release(key):
    remoteKey = translate_key(key)

    if remoteKey == None:
        return

    print("MQTT: Sending key release " + remoteKey + " to MQTT")
    mqtt_send(config['mqtt']['prefix'] + '/cec/' + remoteKey, 'off', True)


def cec_refresh():
    try:
        for id in config['cec']['devices'].split(','):
            cec_send('8F', id=int(id))

    except Exception as e:
        print("Error during refreshing: ", str(e))


def cleanup():
    if mqtt_client is not None:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()
    if cec_client is not None:
        cec_client.Close()


# Minimum seconds between system audio announcements
ANNOUNCE_MIN_INTERVAL = 5
# Seconds between TV power status polls while the TV is on / not on.
# Polled faster while not on: a real power-on is often only visible in the
# poll reply (84 can come ~45 s after the TV starts).
TV_POLL_INTERVAL = 30
TV_POLL_INTERVAL_NOT_ON = 5
# Seconds to wait after connecting for the broker's retained TV state
MQTT_SETTLE_TIME = 2
# Set from libcec callbacks, handled in the main loop
announce_request = threading.Event()
last_announce = 0
# Last known TV power state, None = unknown
tv_power_on = None
# Last 90 reply status digit ('0'..'3'), None = none yet
last_power_reply = None
# TV state the broker holds (retained), None = unknown
published_tv_power = None
# When MQTT last connected, None = disconnected
mqtt_connected_at = None
mqtt_client = None
cec_client = None


class GracefulKiller:
    kill_now = False

    def __init__(self):
        signal.signal(signal.SIGINT, self.exit_gracefully)
        signal.signal(signal.SIGTERM, self.exit_gracefully)

    def exit_gracefully(self, signum, frame):
        self.kill_now = True


try:
    ### Parse config ###
    killer = GracefulKiller()
    try:
        # Environment variables
        for section in config:
            for key, value in config[section].items():
                env = os.getenv(section.upper() + '_' + key.upper())
                if env:
                    shown = '***' if key in SECRET_KEYS else \
                        str(type(value)(env))
                    print("DEBUG: Loaded " + section + '/' + key + ' = ' +
                          shown)
                    config[section][key] = type(value)(env)

        # Do some checks
        if not int(config['cec']['enabled']) == 1:
            raise Exception('CEC is disabled. Can\'t continue.')

    except Exception as e:
        print("ERROR: Could not configure:", str(e))
        exit(1)

    ### Setup CEC ###
    if int(config['cec']['enabled']) == 1:
        print("Initialising CEC...")
        try:
            import cec
            global repeatingKey

            repeatingKey = None

            cec_config = cec.libcec_configuration()
            cec_config.strDeviceName = "DomoAudio"
            cec_config.bActivateSource = 0
            cec_config.deviceTypes.Add(cec.CEC_DEVICE_TYPE_AUDIO_SYSTEM)
            cec_config.clientVersion = cec.LIBCEC_VERSION_CURRENT
            cec_config.SetLogCallback(cec_on_message)
            cec_config.SetKeyPressCallback(cec_on_keypress)
            cec_config.SetCommandCallback(cec_command_callback)
            cec_config.SetAlertCallback(cec_alert_callback)
            cec_client = cec.ICECAdapter.Create(cec_config)
            if not cec_client.Open(config['cec']['port']):
                raise Exception("Could not connect to cec adapter")
            cec_announce_system_audio()
        except Exception as e:
            print("ERROR: Could not initialise CEC:", str(e))
            exit(1)

    ### Setup MQTT ###
    print("Initialising MQTT...")
    mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                              "cec-mqtt-bridge")

    mqtt_client.on_connect = mqtt_on_connect
    mqtt_client.on_message = mqtt_on_message
    mqtt_client.on_disconnect = mqtt_on_disconnect

    if config['mqtt']['user']:
        mqtt_client.username_pw_set(
            config['mqtt']['user'], password=config['mqtt']['password'])

    # Connect in the background and keep retrying: an MQTT outage must not
    # take the CEC side (and with it the TV's ARC link) down.
    mqtt_client.reconnect_delay_set(min_delay=1, max_delay=60)
    mqtt_client.connect_async(config['mqtt']['broker'],
                              int(config['mqtt']['port']), 60)
    mqtt_client.loop_start()

    print("Starting main loop...")
    announce_pending = False
    last_tv_poll = time.time()
    while not killer.kill_now:
        poll_interval = TV_POLL_INTERVAL if tv_power_on else \
            TV_POLL_INTERVAL_NOT_ON
        if time.time() - last_tv_poll >= poll_interval:
            last_tv_poll = time.time()
            try:
                # Give Device Power Status -> TV replies with 90
                cec_send('8F', id=0)
            except Exception as e:
                print("ERROR: Could not poll TV power status:", str(e))

        publish_tv_power()

        if announce_request.wait(timeout=1):
            announce_request.clear()
            announce_pending = True
        # Rate limited, but a request is only deferred, never dropped
        if announce_pending and \
                time.time() - last_announce >= ANNOUNCE_MIN_INTERVAL:
            announce_pending = False
            try:
                cec_announce_system_audio()
            except Exception as e:
                print("ERROR: Could not announce system audio:", str(e))

except KeyboardInterrupt:
    pass

finally:
    cleanup()
