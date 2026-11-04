
import json
import time

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC


# =====================================
# FACEBOOK ACCOUNT CONFIGURATION
# =====================================

PHONE = "YOUR_PHONE_NUMBER"
PASSWORD = "YOUR_PASSWORD"

PROFILE_URL = (
    "https://web.facebook.com/profile.php?id=100081564914299"
)

COOKIE_FILE = "facebook_cookies.json"


# =====================================
# CONSOLE LOGGER
# =====================================

def log(message):
    print(f"[FACEBOOK] {message}", flush=True)


# =====================================
# CHROME CONFIGURATION
# =====================================

options = Options()

# Run Chrome without opening a browser window
options.add_argument("--headless=new")
options.add_argument("--window-size=1365,900")

driver = None


try:

    # =================================
    # START BROWSER
    # =================================

    log("Starting Chrome in headless mode...")

    driver = webdriver.Chrome(options=options)

    wait = WebDriverWait(driver, 60)

    log("Chrome started successfully.")

    # =================================
    # OPEN FACEBOOK
    # =================================

    log("Opening Facebook...")

    driver.get("https://www.facebook.com/")

    log(f"Page loaded: {driver.current_url}")

    # =================================
    # FIND LOGIN FIELDS
    # =================================

    log("Looking for login fields...")

    phone_field = wait.until(
        EC.presence_of_element_located(
            (By.NAME, "email")
        )
    )

    password_field = wait.until(
        EC.presence_of_element_located(
            (By.NAME, "pass")
        )
    )

    log("Login fields located.")

    # =================================
    # ENTER CREDENTIALS
    # =================================

    log("Entering phone number...")

    phone_field.send_keys(PHONE)

    log("Entering password...")

    password_field.send_keys(PASSWORD)

    # =================================
    # CLICK UPDATED LOGIN BUTTON
    # =================================

    log("Locating Facebook login button...")

    login_button = wait.until(
        EC.element_to_be_clickable(
            (
                By.XPATH,
                "//div[@role='button' and @aria-label='Log in']"
            )
        )
    )

    log("Login button located.")

    login_button.click()

    log("Login button clicked successfully.")

    # =================================
    # CHECK LOGIN STATUS
    # =================================

    log("Waiting for Facebook response...")

    time.sleep(5)

    current_url = driver.current_url.lower()

    if "checkpoint" in current_url:

        log("SECURITY CHECKPOINT DETECTED.")

    elif "login" in current_url:

        log("Login page still active.")

    else:

        log("Checking authentication cookies...")

    cookies = driver.get_cookies()

    authenticated = any(
        cookie["name"] == "c_user"
        for cookie in cookies
    )

    # =================================
    # AUTHENTICATION RESULT
    # =================================

    if not authenticated:

        log("LOGIN NOT CONFIRMED.")
        log("No authenticated session detected.")

    else:

        log("LOGGED IN SUCCESSFULLY.")

        # =================================
        # OPEN PROFILE
        # =================================

        log("Redirecting to Facebook profile...")

        driver.get(PROFILE_URL)

        time.sleep(5)

        log(f"Current URL: {driver.current_url}")

        # =================================
        # SAVE COOKIES
        # =================================

        log("Exporting browser cookies...")

        cookies = driver.get_cookies()

        with open(COOKIE_FILE, "w") as file:

            json.dump(
                cookies,
                file,
                indent=4
            )

        log(f"Cookies saved to {COOKIE_FILE}")

        log("PROCESS COMPLETED SUCCESSFULLY.")

except Exception as error:

    log(f"ERROR: {error}")

finally:

    if driver:

        log("Closing Chrome...")

        driver.quit()

    log("Script terminated.")
