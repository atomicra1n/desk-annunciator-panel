import board
import digitalio
import pwmio
import time
import os
import tiles
import json

# wifi
import wifi
import socketpool
import ssl

pool = None
requests = None

# buttons
btn_ack = digitalio.DigitalInOut(board.GP2)
btn_ack.direction = digitalio.Direction.INPUT
btn_ack.pull = digitalio.Pull.UP

btn_reset = digitalio.DigitalInOut(board.GP3)
btn_reset.direction = digitalio.Direction.INPUT
btn_reset.pull = digitalio.Pull.UP

btn_test = digitalio.DigitalInOut(board.GP4)
btn_test.direction = digitalio.Direction.INPUT
btn_test.pull = digitalio.Pull.UP

# max7219 display
# these go through level shifters so everything is INVERTED!!!
# pico HIGH = max7219 LOW
disp_din = digitalio.DigitalInOut(board.GP11)
disp_din.direction = digitalio.Direction.OUTPUT
disp_clk = digitalio.DigitalInOut(board.GP10)
disp_clk.direction = digitalio.Direction.OUTPUT
disp_cs = digitalio.DigitalInOut(board.GP13)
disp_cs.direction = digitalio.Direction.OUTPUT

def disp_send(addr, data):
    disp_cs.value = True
    # send 16 bits with most significant bit first, all bits inverted
    for val in [addr, data]:
        for bit in range(7, -1, -1):
            if (val >> bit) & 1:
                disp_din.value = False # inverted meaning pico low, max sees high
            else:
                disp_din.value = True
            disp_clk.value = True
            disp_clk.value = False
    disp_cs.value = False

def disp_setup():
    disp_send(0x0C, 0x01)  # not shutdown
    disp_send(0x09, 0xFF)  # decode
    disp_send(0x0B, 0x07)  # scan all 8
    disp_send(0x0A, 0x07)  # brightness
    disp_send(0x0F, 0x00)  # test off
    for d in range(1, 9):
        disp_send(d, 0x0F)

def disp_number(start_digit, text):
    # show a string of digits
    pos = start_digit
    for ch in text:
        if ch == '.':
            # add dot to previous digit
            if pos > start_digit:
                # resend previous digit with dot 
                prev = text[text.index('.') - 1]
                if prev.isdigit():
                    disp_send(10 - pos, int(prev) | 0x80)
        elif ch == ' ':
            disp_send(9 - pos, 0x0F)
            pos = pos + 1
        elif ch.isdigit():
            disp_send(9 - pos, int(ch))
            pos = pos + 1

def show_readings(cpm, usvh):
    # cpm on digits 1-4, usvh on 5-8
    disp_number(1, "{:4d}".format(int(cpm)))

    if usvh < 10:
        usv_str = "{:5.2f}".format(usvh)
    elif usvh < 100:
        usv_str = "{:5.1f}".format(usvh)
    else:
        usv_str = "{:4d}".format(int(usvh))
    disp_number(5, usv_str)

# sounds are just simple beeps for now
def beep(freq, ms):
    p = pwmio.PWMOut(board.GP15, frequency=freq, duty_cycle=32768)
    time.sleep(ms / 1000)
    p.deinit()

def horn():
    beep(800, 100)
    beep(1200, 100)

def click():
    beep(2500, 5)

# --------------------------------------
# BEGIN MAIN LOOP
# ---------------------------------------

# config from settings.toml
GEIGER_IP = os.getenv("GEIGER_IP", "")
DEMO_MODE = str(os.getenv("DEMO_MODE", "1")) == "1"
STATS_URL = os.getenv("STATS_URL", "")
STATS_ID = os.getenv("STATS_ID", "")
STATS_SECRET = os.getenv("STATS_SECRET", "")

# geiger alarms config
RAD_HIGH = 0.5 # usvh
RAD_HIHI = 2.0  # usvh
HV_LOW = 350   # volts, below this is considered hv fault
HV_HIGH = 450
RATE_THRESH = 20 # cpm jump in one reading
WK_GOAL = 10 # lessons per day

# connect wifi
def wifi_connect():
    global pool, requests
    ssid = os.getenv("CIRCUITPY_WIFI_SSID")
    if not ssid:
        print("no wifi configured")
        return False
    try:
        print("connecting to", ssid)
        wifi.radio.connect(ssid, os.getenv("CIRCUITPY_WIFI_PASSWORD", ""))
        print("connected, ip:", wifi.radio.ipv4_address)
        pool = socketpool.SocketPool(wifi.radio)
        # needs adafruit_requests in lib/ so we safely try to import
        import adafruit_requests
        requests = adafruit_requests.Session(pool, ssl.create_default_context())
        return True
    except Exception as e:
        print("wifi failed:", e)
        return False

# data fetching
last_geiger = {}
prev_total = -1
no_count_since = 0

def poll_geiger():
    global last_geiger
    if not pool or not GEIGER_IP:
        return None
    s = pool.socket(pool.AF_INET, pool.SOCK_STREAM)
    try:
        s.settimeout(3)
        s.connect((GEIGER_IP, 80))
        # send it in one go
        s.send(b"GET /api/data HTTP/1.0\r\n\r\n")
        buf = bytearray(256)
        reply = b""
        while True:
            n = s.recv_into(buf)
            if n == 0:
                break
            reply += bytes(buf[:n])
        last_geiger = json.loads(str(reply.split(b"\r\n\r\n", 1)[1], "utf-8"))
        return last_geiger
    except Exception as e:
        print("geiger failed:", e)
        return None
    finally:
        s.close()

def check_rain():
    # open-meteo free api
    if not requests:
        return False
    try:
        # brno coordinates
        url = "https://api.open-meteo.com/v1/forecast?latitude=49.19&longitude=16.61&daily=precipitation_sum&timezone=Europe/Prague&forecast_days=1"
        r = requests.get(url, timeout=10)
        data = r.json()
        r.close()
        precip = data["daily"]["precipitation_sum"][0]
        return precip > 0.5  # more than 0.5mm = rain
    except Exception as e:
        print("rain failed:", e)
        return False
    
def check_study():
    if not requests or not STATS_URL:
        return None
    try:
        r = requests.get(
            STATS_URL,
            headers={"CF-Access-Client-Id": STATS_ID, "CF-Access-Client-Secret": STATS_SECRET},
            timeout=10,
        )
        if r.status_code != 200:
            print("study failed, status:", r.status_code)
            r.close()
            return None
        data = r.json()
        r.close()
        wk = data["wanikani"]
        reviews = wk["reviews_available"] or 0
        lessons = wk["lessons_available"] or 0
        done = wk["lessons_done_today"] or 0
        anki = data["anki"]["reviews_due"] or 0
        print("wk reviews:", reviews, "lessons:", lessons, "done:", done, "anki:", anki)
        return reviews, lessons, done, anki
    except Exception as e:
        print("study failed:", e)
        return None

# -----

tiles.setup()
disp_setup()
click()

has_wifi = DEMO_MODE or wifi_connect()

while not has_wifi:
    print("no wifi, trying again in 10 seconds")
    tiles.shift_out([i == 5 for i in range(12)]) # COMM LOST
    time.sleep(10)
    has_wifi = wifi_connect()

print("annunciator panel")
if DEMO_MODE:
    print("running in demo mode")

# state
cpm = 0
usvh = 0.0
prev_ack = True
prev_reset = True
prev_test = True
test_held = False

# demo
demo_tiles = [0, 1, 4, 8]
demo_idx = 0
demo_timer = time.monotonic()
demo_on = False
demo_tile = -1

# timer for non demo mode
poll_timer = time.monotonic()
rain_timer = time.monotonic() - 600
fails = 0
prev_cpm = None
wk_timer = time.monotonic() - 600
rain_alarm = False
POLL_INTERVAL = 5 # seconds
RAIN_INTERVAL = 600 # check rain every 10 min

show_readings(0, 0.0)

while True:
    now = time.monotonic()

    if DEMO_MODE:
        if now - demo_timer > 3.5:
            demo_timer = now
            if demo_on:
                tiles.set_condition(demo_tile, False)
                demo_on = False
                cpm = 22
                usvh = 0.14
            else:
                demo_tile = demo_tiles[demo_idx]
                tiles.set_condition(demo_tile, True)
                demo_idx = (demo_idx + 1) % len(demo_tiles)
                demo_on = True
                if demo_tile < 4:
                    cpm = 380
                    usvh = cpm * 0.0066
    else:
        # check geiger
        if now - poll_timer > POLL_INTERVAL:
            poll_timer = now
            data = poll_geiger()

            if data is None:
                fails = fails + 1
                if fails % 12 == 0 and not wifi.radio.connected:
                    wifi_connect()
                if fails >= 3:
                    tiles.set_condition(5, True) # COMM LOST
                    tiles.set_condition(7, True) # API ERROR
            else:
                fails = 0
                tiles.set_condition(5, False)
                tiles.set_condition(7, False)

                cpm = data.get("cpm", 0)
                usvh = data.get("usvh", 0)
                hv = data.get("hv", 0)
                total = data.get("total", 0)

                # rad alarms
                tiles.set_condition(0, usvh > RAD_HIGH) # RAD HIGH
                tiles.set_condition(1, usvh > RAD_HIHI) # RAD HI-HI
                if prev_cpm is not None:
                    tiles.set_condition(4, cpm - prev_cpm > RATE_THRESH) # RATE RISE
                prev_cpm = cpm

                # hv fault
                tiles.set_condition(2, hv < HV_LOW or hv > HV_HIGH)

                # tube fail if counts havent changed in 30 seconds
                if total == prev_total:
                    if no_count_since == 0:
                        no_count_since = now
                    elif now - no_count_since > 60:
                        tiles.set_condition(3, True) # TUBE FAIL
                else:
                    no_count_since = 0
                    tiles.set_condition(3, False)
                prev_total = total

                # wifi signal
                try:
                    rssi = data.get("rssi", 0)
                    tiles.set_condition(6, rssi < -75 and rssi != 0)
                except:
                    pass

        # rain check
        if now - rain_timer > RAIN_INTERVAL:
            rain_timer = now
            rain_alarm = check_rain()
            tiles.set_condition(11, rain_alarm)  # RAIN TODAY

        # wanikani and anki check every 5 minutes
        if now - wk_timer > 300:
            wk_timer = now
            study = check_study()
            if study:
                reviews, lessons, done, anki = study
                tiles.set_condition(8, reviews > 0) # WK REVIEWS
                tiles.set_condition(9, lessons > 0 and done < WK_GOAL) # WK LESSONS
                tiles.set_condition(10, anki > 0) # ANKI DUE

    # buttons
    a = btn_ack.value
    r = btn_reset.value
    t = btn_test.value

    if not a and prev_ack:
        tiles.ack()
        beep(1800, 40)

    if not r and prev_reset:
        tiles.reset()
        click()

    if not t and prev_test:
        test_held = True
    if t and not prev_test:
        test_held = False

    prev_ack = a
    prev_reset = r
    prev_test = t

    # test overrides everything
    if test_held:
        tiles.shift_out([True] * 12)
    else:
        tiles.update()
        show_readings(cpm, usvh)

    # horn when something is flashing
    if "FLASH" in tiles.states[:8] and not test_held:
        horn()

    time.sleep(0.05)