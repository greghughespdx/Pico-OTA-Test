import network
import ntptime
import utime
import machine
import uasyncio
from machine import Pin, UART

# ==============================
#       LCD MODULE IMPORTS
# ==============================
from LCD1602 import LCD  # Ensure this library is uploaded to your Pico W

# ==============================
#       CONFIGURATION
# ==============================
WIFI_SSID = "your-wifi-name"
WIFI_PASSWORD = "your-wifi-password"

GMT_OFFSET = -8  # Changed from -5 to -8 for timezone adjustment
NTP_UPDATE_INTERVAL = 12 * 60 * 60  # 12 hours in seconds

LIGHT_ON_DURATION       = 30    # seconds
WARNING_FLASH_DURATION  = 15    # seconds
RADIO_CLICK_WINDOW      = 5     # seconds
MIN_CLICK_DURATION      = 100   # ms
FLASH_OFF_TIME          = 250   # ms
FLASH_CYCLE_TIME        = 2000  # ms

RUNWAY_LIGHT_PIN        = 17
ONBOARD_LED_PIN         = 25
RADIO_INPUT_PIN         = 12
MOMENTARY_BUTTON_PIN    = 15

# (Optional) If you have a "turn off time" like midnight:
TURN_OFF_TIME = "2300"   # e.g., "2300" for 11:00 PM

# GPS configuration (if parsing GPS for time)
# GPS_BAUDRATE = 9600
# GPS_TX_PIN   = 4
# GPS_RX_PIN   = 5

# ==============================
#       GLOBAL STATE
# ==============================
wlan = None
last_ntp_sync = 0
time_source = "?"  # "N"=NTP, "G"=GPS, "D"=DST, "?"=unknown

lights_on          = False
lights_on_timer    = 0
warning_flashing   = False
warning_start_time = None
activation_clicks  = []

press_start_time_radio     = None
press_start_time_momentary = None

last_flash_cycle_time = None  # Initialize as None
flash_task_running    = False  # Flag to prevent multiple flash tasks

# Initialize Pins
runway_light      = Pin(RUNWAY_LIGHT_PIN, Pin.OUT)
onboard_led       = Pin(ONBOARD_LED_PIN, Pin.OUT)
radio_input       = Pin(RADIO_INPUT_PIN, Pin.IN, Pin.PULL_DOWN)
momentary_button  = Pin(MOMENTARY_BUTTON_PIN, Pin.IN, Pin.PULL_DOWN)

# GPS UART (if using GPS)
# gps_uart   = UART(1, baudrate=GPS_BAUDRATE, tx=Pin(GPS_TX_PIN), rx=Pin(GPS_RX_PIN))
# gps_buffer = b""

# ==============================
#       LCD CONTROL
# ==============================
LCD_ENABLED = True  # Set to True to enable the LCD
LCD_I2C_ADDR = 0x27  # Common I2C address for LCDs; verify yours

lcd = None  # Will be initialized in init_lcd()

def init_lcd():
    global lcd
    if not LCD_ENABLED:
        print_with_timestamp("[LCD] Disabled.")
        return
    try:
        lcd = LCD(addr=LCD_I2C_ADDR, blen=1)
        lcd.clear()
        lcd.write(0, 0, "Runway Lights")
        lcd.write(0, 1, "Initializing...")
        print_with_timestamp("[LCD] Initialized successfully.")
    except Exception as e:
        print_with_timestamp(f"[LCD] Initialization failed: {e}")

def pad_string(s, length):
    """Pads the string `s` with spaces to make it `length` characters long."""
    if len(s) < length:
        return s + ' ' * (length - len(s))
    else:
        return s[:length]

def update_lcd_display():
    if not LCD_ENABLED or lcd is None:
        return
    try:
        # Line 1: Lights status and click count
        status_str = "ON" if lights_on else "OFF"
        clicks_str = str(len(activation_clicks))
        line1 = f"Lights:{status_str} Clk:{clicks_str}"
        line1 = pad_string(line1, 16)  # Pad to 16 characters

        # Line 2: Timer and local time with time source
        if lights_on:
            remaining = int(lights_on_timer - utime.time())
            if remaining < 0:
                remaining = 0
        else:
            remaining = 0

        ltime = get_local_time_tuple()
        hour = ltime[3]
        minute = ltime[4]
        second = ltime[5]
        time_str = f"{time_source}{hour:02}:{minute:02}:{second:02}"
        line2 = f"T:{remaining}s {time_str}"
        line2 = pad_string(line2, 16)  # Pad to 16 characters

        # Update LCD
        lcd.write(0, 0, line1)
        lcd.write(0, 1, line2)
    except Exception as e:
        print_with_timestamp(f"[LCD] Update failed: {e}")

# ==============================
#       HELPER FUNCTIONS
# ==============================
def get_current_time_with_fractions():
    """
    Returns the current time with hundredths of a second.
    Format: (hour, minute, second, hundredths)
    """
    local_time = get_local_time_tuple()
    current_tick_ms = utime.ticks_ms()
    # Calculate milliseconds within the current second
    # Assuming utime.ticks_ms() wraps around, we take modulo 1000
    elapsed_ms = current_tick_ms % 1000
    hundredths = elapsed_ms // 10  # Convert to hundredths
    return (local_time[3], local_time[4], local_time[5], hundredths)

def print_with_timestamp(message):
    """Prints a message with a date/time stamp (including hundredths of a second) to the shell."""
    hour, minute, second, hundredths = get_current_time_with_fractions()
    time_str = f"{hour:02}:{minute:02}:{second:02}.{hundredths:02}"
    print(f"[{time_str}] {message}")

def set_light_state(state: bool):
    """Turn runway light + onboard LED on or off."""
    try:
        runway_light.value(state)
        onboard_led.value(state)
        print_with_timestamp(f"[Lights] {'ON' if state else 'OFF'}")
    except Exception as e:
        print_with_timestamp(f"[Lights] Failed to set state: {e}")

def connect_wifi():
    global wlan
    if wlan is None:
        wlan = network.WLAN(network.STA_IF)
        wlan.active(True)
    if wlan.isconnected():
        print_with_timestamp("[WiFi] Already connected.")
        return

    print_with_timestamp("[WiFi] Connecting to WiFi...")
    wlan.connect(WIFI_SSID, WIFI_PASSWORD)

    timeout_ms = utime.ticks_ms() + 15000  # 15-second wait
    while not wlan.isconnected() and utime.ticks_diff(utime.ticks_ms(), timeout_ms) < 0:
        utime.sleep_ms(100)

    if wlan.isconnected():
        ip_info = wlan.ifconfig()
        print_with_timestamp(f"[WiFi] Connected: {ip_info}")
    else:
        print_with_timestamp("[WiFi] Connection timed out.")

def sync_time_with_ntp():
    global last_ntp_sync, time_source
    try:
        print_with_timestamp("[NTP] Attempting to update time...")
        ntptime.settime()
        last_ntp_sync = utime.time()
        time_source = "N"
        print_with_timestamp("[NTP] Time synced OK.")
    except Exception as e:
        print_with_timestamp(f"[NTP] Failed: {e}")

def get_local_time_tuple():
    """
    Return local time as (year, month, day, hour, minute, second, wday, yday),
    factoring in GMT_OFFSET and DST if applicable.
    """
    global time_source  # Declare as global

    t_utc = utime.time()
    t_local = t_utc + (GMT_OFFSET * 3600)
    local_tuple = utime.localtime(t_local)

    year, month, day, hour, minute, second, wday, yday = local_tuple

    # Check and apply DST
    if is_dst_active(year, month, day, wday):
        t_local += 3600  # Add one hour for DST
        local_tuple = utime.localtime(t_local)
        time_source = "D"  # Indicate DST applied

    return local_tuple

def is_dst_active(year, month, day, wday):
    """
    Determine if DST is active based on U.S. DST rules:
    - Starts second Sunday in March
    - Ends first Sunday in November
    """
    if month < 3 or month > 11:
        return False
    if 4 <= month <= 10:
        return True
    if month == 3:
        # Find second Sunday
        first_sunday = 1 + ((6 - wday_for_ymd(year, 3, 1)) % 7)
        second_sunday = first_sunday + 7
        return day >= second_sunday
    if month == 11:
        # Find first Sunday
        first_sunday = 1 + ((6 - wday_for_ymd(year, 11, 1)) % 7)
        return day < first_sunday
    return False

def wday_for_ymd(year, month, day):
    """
    Compute the weekday for a given date (year, month, day).
    Returns 0=Monday, 6=Sunday.
    """
    # Using Zeller's Congruence
    if month < 3:
        month += 12
        year -= 1
    K = year % 100
    J = year // 100
    q = day
    m = month
    h = (q + ((13*(m + 1)) // 5) + K + (K //4) + (J //4) + (5*J)) % 7
    # Zeller's: 0=Saturday, 1=Sunday, ..., 6=Friday
    # Convert to 0=Monday, ..., 6=Sunday
    if h == 0:
        return 5  # Saturday -> Friday
    elif h == 1:
        return 6  # Sunday -> Saturday
    else:
        return h - 2  # Monday=0,..., Friday=4

def warning_flash():
    global warning_flashing, last_flash_cycle_time, warning_start_time
    try:
        current_ms = utime.ticks_ms()
        if warning_start_time is None:
            warning_start_time = current_ms
            last_flash_cycle_time = current_ms

        if utime.ticks_diff(current_ms, warning_start_time) > (WARNING_FLASH_DURATION * 1000):
            warning_flashing = False
            warning_start_time = None
            set_light_state(0)
            print_with_timestamp("[Flash] Warning flashing ended.")
            return

        cycle_progress = utime.ticks_diff(current_ms, last_flash_cycle_time)
        if cycle_progress < FLASH_OFF_TIME:
            set_light_state(0)
        elif cycle_progress < (FLASH_OFF_TIME * 2):
            set_light_state(1)
        elif cycle_progress < (FLASH_OFF_TIME * 3):
            set_light_state(0)
        elif cycle_progress < FLASH_CYCLE_TIME:
            set_light_state(1)
        else:
            last_flash_cycle_time = current_ms
    except Exception as e:
        print_with_timestamp(f"[Flash] Error during flashing: {e}")

async def timer_reset_flash():
    global lights_on, lights_on_timer, last_flash_cycle_time, flash_task_running
    if flash_task_running:
        return  # Prevent multiple instances
    flash_task_running = True
    try:
        print_with_timestamp("[Flash] Starting flash sequence.")
        set_light_state(0)
        await uasyncio.sleep(FLASH_OFF_TIME / 1000)  # 0.25 seconds
        set_light_state(1)
        print_with_timestamp("[Flash] Light ON.")
        await uasyncio.sleep(FLASH_OFF_TIME / 1000)
        set_light_state(0)
        print_with_timestamp("[Flash] Light OFF.")
        await uasyncio.sleep(FLASH_OFF_TIME / 1000)
        set_light_state(1)
        print_with_timestamp("[Flash] Light ON.")

        lights_on = True
        lights_on_timer = utime.time() + LIGHT_ON_DURATION
        last_flash_cycle_time = utime.ticks_ms()
        print_with_timestamp("[Flash] Flash sequence completed.")
    except Exception as e:
        print_with_timestamp(f"[Flash] Exception in timer_reset_flash: {e}")
    finally:
        flash_task_running = False

# ---------------------------
#   Interrupt-based Click Detection
# ---------------------------
DEBOUNCE_TIME_MS = 200  # 200 milliseconds debounce period

last_press_time_radio     = 0
last_press_time_momentary = 0

def radio_pin_handler(pin):
    global press_start_time_radio, activation_clicks, last_press_time_radio
    try:
        current_ms = utime.ticks_ms()
        if pin.value() == 1:  # rising edge
            press_start_time_radio = current_ms
        else:  # falling edge
            if press_start_time_radio is not None:
                duration = utime.ticks_diff(current_ms, press_start_time_radio)
                press_start_time_radio = None
                if duration >= MIN_CLICK_DURATION:
                    # Debounce: Check if enough time has passed since the last press
                    if utime.ticks_diff(current_ms, last_press_time_radio) > DEBOUNCE_TIME_MS:
                        activation_clicks.append(current_ms)
                        last_press_time_radio = current_ms
                        print_with_timestamp("[Interrupt] Radio click detected.")
    except Exception as e:
        print_with_timestamp(f"[Interrupt] Radio pin handler error: {e}")

def momentary_pin_handler(pin):
    global press_start_time_momentary, activation_clicks, last_press_time_momentary
    try:
        current_ms = utime.ticks_ms()
        if pin.value() == 1:
            press_start_time_momentary = current_ms
        else:
            if press_start_time_momentary is not None:
                duration = utime.ticks_diff(current_ms, press_start_time_momentary)
                press_start_time_momentary = None
                if duration >= MIN_CLICK_DURATION:
                    # Debounce: Check if enough time has passed since the last press
                    if utime.ticks_diff(current_ms, last_press_time_momentary) > DEBOUNCE_TIME_MS:
                        activation_clicks.append(current_ms)
                        last_press_time_momentary = current_ms
                        print_with_timestamp("[Interrupt] Momentary button click detected.")
    except Exception as e:
        print_with_timestamp(f"[Interrupt] Momentary button handler error: {e}")

# Attach interrupt handlers
radio_input.irq(trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING, handler=radio_pin_handler)
momentary_button.irq(trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING, handler=momentary_pin_handler)

def check_gps_data():
    """Placeholder for reading GPS. If you parse NMEA here, set time_source='G' as needed."""
    # Implement your GPS parsing logic here
    pass

# ==============================
#       ASYNC TASKS
# ==============================
async def main_logic():
    """Runway light control logic."""
    print_with_timestamp("[Main] Starting main logic loop...")
    global warning_flashing, warning_start_time
    while True:
        try:
            now_ms = utime.ticks_ms()
            # Clean out stale clicks
            global activation_clicks, lights_on, lights_on_timer
            activation_clicks = [
                t for t in activation_clicks
                if utime.ticks_diff(now_ms, t) <= (RADIO_CLICK_WINDOW * 1000)
            ]
            # Commented out the following line as per your request
            # print_with_timestamp(f"[Main] Activation clicks cleaned: {len(activation_clicks)}")

            # Check if 5 clicks occurred within the window
            if len(activation_clicks) >= 5:
                activation_clicks.clear()
                lights_on = True
                lights_on_timer = utime.time() + LIGHT_ON_DURATION
                print_with_timestamp("[Main] Lights turned ON via clicks.")
                uasyncio.create_task(timer_reset_flash())  # Run without blocking

            # Check for turn-off time
            if TURN_OFF_TIME and lights_on:
                ltime = get_local_time_tuple()
                try:
                    scheduled_hhmm = int(TURN_OFF_TIME)
                except ValueError:
                    # If TURN_OFF_TIME contains non-integer characters
                    scheduled_hhmm = 0
                current_hhmm = int(f"{ltime[3]:02}{ltime[4]:02}")
                if current_hhmm == scheduled_hhmm and not warning_flashing:
                    warning_flashing = True
                    print_with_timestamp("[Main] Scheduled turn-off time reached. Starting warning flash.")

            # Check if lights_on_timer expired
            if lights_on:
                now_sec = utime.time()
                remain = lights_on_timer - now_sec
                print_with_timestamp(f"[Main] Timer remaining: {remain} seconds.")
                if remain <= 0:
                    set_light_state(0)
                    lights_on = False
                    lights_on_timer = 0
                    warning_flashing = False
                    warning_start_time = None
                    print_with_timestamp("[Main] Lights timer expired. Lights turned OFF.")
                else:
                    # Last-minute flash
                    if remain <= WARNING_FLASH_DURATION and not warning_flashing:
                        warning_flashing = True
                        warning_start_time = utime.ticks_ms()
                        print_with_timestamp("[Main] Warning flash started.")

            # If flashing, execute flash pattern
            if warning_flashing:
                warning_flash()

            # Optional: Check GPS data
            check_gps_data()
        except Exception as e:
            print_with_timestamp(f"[Main] Exception: {e}")

        await uasyncio.sleep(0.05)  # Sleep for 50 ms

async def status_task():
    """Print IP, wifi, timeSource every 120s."""
    while True:
        try:
            if wlan and wlan.isconnected():
                ip = wlan.ifconfig()[0]
            else:
                ip = "Not connected"
            print_with_timestamp(f"[Status] IP={ip}, timeSource={time_source}, wifiConnected={wlan.isconnected() if wlan else False}")
        except Exception as e:
            print_with_timestamp(f"[Status] Exception: {e}")
        await uasyncio.sleep(120)

async def heartbeat_task():
    """Periodically log the heartbeat to ensure the system is alive."""
    while True:
        try:
            print_with_timestamp("[Heartbeat] System is alive.")
        except Exception as e:
            print_with_timestamp(f"[Heartbeat] Exception: {e}")
        await uasyncio.sleep(60)  # Log every 60 seconds

async def update_lcd_task():
    """Periodically update the LCD display."""
    while True:
        update_lcd_display()
        await uasyncio.sleep(0.1)  # Update every tenth of a second

# ==============================
#       HTTP SERVER HANDLER
# ==============================
async def http_handler(reader, writer):
    try:
        global lights_on, lights_on_timer, warning_flashing, warning_start_time  # Declare globals

        req_line = await reader.readline()
        if not req_line:
            await writer.awrite(b"HTTP/1.0 400 Bad Request\r\n\r\n")
            print_with_timestamp("[HTTP] Received empty request. Responded with 400.")
            return
        req_line = req_line.decode().strip()
        print_with_timestamp(f"[HTTP] Received request: {req_line}")
        # Read and ignore headers
        while True:
            hdr = await reader.readline()
            if not hdr or hdr == b"\r\n":
                break

        # Parse request
        parts = req_line.split()
        if len(parts) < 2:
            await writer.awrite(b"HTTP/1.0 400 Bad Request\r\n\r\n")
            print_with_timestamp("[HTTP] Malformed request. Responded with 400.")
            return

        method, path = parts[0], parts[1]

        if method == "GET":
            if path.startswith("/activate_timer"):
                # Activate timer to turn on
                lights_on = True
                lights_on_timer = utime.time() + LIGHT_ON_DURATION
                print_with_timestamp("[HTTP] Activate Timer to Turn On via web.")
                uasyncio.create_task(timer_reset_flash())  # Run without blocking
                # Redirect back to main page
                http_resp = b"HTTP/1.0 302 Found\r\nLocation: /\r\n\r\n"
                await writer.awrite(http_resp)
                return
            elif path.startswith("/turn_on_until"):
                # Turn on until scheduled time
                lights_on = True
                # Convert scheduled time to epoch time
                ltime = get_local_time_tuple()
                scheduled_hhmm = TURN_OFF_TIME
                if scheduled_hhmm and len(scheduled_hhmm) == 4:
                    try:
                        scheduled_hour = int(scheduled_hhmm[:2])
                        scheduled_minute = int(scheduled_hhmm[2:])
                        # Set the scheduled off time to today at scheduled_hour:scheduled_minute
                        scheduled_time = utime.mktime((
                            ltime[0],  # Year
                            ltime[1],  # Month
                            ltime[2],  # Day
                            scheduled_hour,
                            scheduled_minute,
                            0,         # Second
                            ltime[6],  # Weekday
                            ltime[7],  # Yearday
                            0          # DST flag
                        ))
                        if scheduled_time <= utime.time():
                            # If scheduled time already passed today, set for tomorrow
                            scheduled_time += 24 * 3600
                        lights_on_timer = scheduled_time
                        print_with_timestamp("[HTTP] Lights turned ON until scheduled time via web.")
                    except ValueError:
                        # If TURN_OFF_TIME contains non-integer characters
                        lights_on_timer = utime.time() + (24 * 3600)  # 24 hours
                        print_with_timestamp("[HTTP] Invalid TURN_OFF_TIME format. Set to 24h by default.")
                else:
                    # If TURN_OFF_TIME is not set or invalid, default to a long duration
                    lights_on_timer = utime.time() + (24 * 3600)  # 24 hours
                    print_with_timestamp("[HTTP] Lights turned ON until scheduled time via web. (Invalid TURN_OFF_TIME, set to 24h)")
                # Ensure lights are on
                set_light_state(1)
                # Remove any existing warning flashes
                warning_flashing = False
                warning_start_time = None
                # Redirect back to main page
                http_resp = b"HTTP/1.0 302 Found\r\nLocation: /\r\n\r\n"
                await writer.awrite(http_resp)
                return
            elif path.startswith("/off"):
                # Turn lights off
                set_light_state(0)
                lights_on = False
                lights_on_timer = 0
                warning_flashing = False
                warning_start_time = None
                print_with_timestamp("[HTTP] Lights turned OFF via web.")
                # Redirect back to main page
                http_resp = b"HTTP/1.0 302 Found\r\nLocation: /\r\n\r\n"
                await writer.awrite(http_resp)
                return
            elif path.startswith("/status"):
                # Return current status
                status = "ON" if lights_on else "OFF"
                await writer.awrite(b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\n" + status.encode())
                print_with_timestamp(f"[HTTP] Responded with status: {status}")
                return
            else:
                # Serve the main page with buttons
                html = f"""
                <!DOCTYPE html>
                <html>
                <head>
                    <title>Twin Oaks PCL</title>
                    <meta name="viewport" content="width=device-width, initial-scale=1.0">
                    <style>
                        body {{
                            font-size: 1.5em;
                            text-align: center;
                            padding-top: 50px;
                            background-color: #f0f0f0;
                            font-family: Arial, sans-serif;
                        }}
                        button {{
                            width: 80%;
                            padding: 15px;
                            margin: 10px;
                            font-size: 1em;
                            border: none;
                            border-radius: 10px;
                            background-color: #4CAF50;
                            color: white;
                            cursor: pointer;
                        }}
                        button:hover {{
                            background-color: #45a049;
                        }}
                        .button-off {{
                            background-color: #f44336;
                        }}
                        .button-off:hover {{
                            background-color: #da190b;
                        }}
                        .button-timer {{
                            background-color: #008CBA;
                        }}
                        .button-timer:hover {{
                            background-color: #007bb5;
                        }}
                    </style>
                    <script>
                        function updateStatus() {{
                            fetch('/status')
                                .then(response => response.text())
                                .then(data => {{
                                    document.getElementById('status').innerText = data;
                                }})
                                .catch(error => console.error('Error fetching status:', error));
                        }}
                        setInterval(updateStatus, 1000); // Update every 1 second
                        window.onload = updateStatus; // Initial load
                    </script>
                </head>
                <body>
                    <h1>Twin Oaks PCL</h1>
                    <p>Current Status: <strong id="status">Loading...</strong></p>
                    <form action="/activate_timer" method="get">
                        <button type="submit" class="button-timer">Lights On: {LIGHT_ON_DURATION} Seconds</button>
                    </form>
                    <form action="/turn_on_until" method="get">
                        <button type="submit" class="button-timer">Lights On: Until {TURN_OFF_TIME}</button>
                    </form>
                    <form action="/off" method="get">
                        <button type="submit" class="button-off">Turn Lights Off</button>
                    </form>
                </body>
                </html>
                """
                http_resp = "HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n" + html
                await writer.awrite(http_resp.encode())
    except Exception as e:
        print_with_timestamp(f"[HTTP] Error: {e}")
        try:
            await writer.awrite(b"HTTP/1.0 500 Internal Server Error\r\n\r\n")
        except:
            pass
    finally:
        try:
            await writer.awrite(b"")
            await writer.aclose()
        except Exception as e:
            print_with_timestamp(f"[HTTP] Error closing connection: {e}")

async def web_server():
    """Asynchronous web server."""
    try:
        server = await uasyncio.start_server(http_handler, "0.0.0.0", 80)
        print_with_timestamp("[Web] Server started on http://0.0.0.0:80")
        # Replace `sleep_forever()` with an infinite loop and long sleep
        while True:
            await uasyncio.sleep(3600)  # Sleep for 1 hour
    except OverflowError as oe:
        print_with_timestamp(f"[Web] OverflowError: {oe}")
    except Exception as e:
        print_with_timestamp(f"[Web] Server error: {e}")

# ==============================
#           MAIN
# ==============================
async def main():
    # 1. Connect to Wi-Fi
    connect_wifi()
    if wlan and wlan.isconnected():
        ip = wlan.ifconfig()[0]
        print_with_timestamp(f"[Startup] Pico IP Address: {ip}")

    # 2. Sync time with NTP if connected
    if wlan and wlan.isconnected():
        sync_time_with_ntp()

    # 3. Initialize LCD (if enabled)
    init_lcd()

    # 4. Create and start async tasks
    uasyncio.create_task(web_server())         # Start HTTP server
    uasyncio.create_task(status_task())        # Start status printer
    uasyncio.create_task(update_lcd_task())    # Start LCD updater
    uasyncio.create_task(heartbeat_task())     # Start heartbeat

    # 5. Start main logic loop
    await main_logic()

# ==============================
#           RUN
# ==============================
try:
    uasyncio.run(main())
except Exception as e:
    print_with_timestamp(f"[Main] Critical exception: {e}")
