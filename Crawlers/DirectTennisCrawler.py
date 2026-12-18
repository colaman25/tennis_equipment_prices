import numpy as np
import pandas as pd
import requests
import time
import logging
import os
from datetime import datetime
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from selenium import webdriver

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.action_chains import ActionChains
from selenium.common.exceptions import InvalidSessionIdException, TimeoutException, WebDriverException

import config
from data import makeListingId

from pymongo import MongoClient

MONGOCNX = config.mongo_cnx_string
MONGODB_NAME = 'tennis_prod'
MONGODB_COLLECTION = 'tennisprod'
SOURCE = 'Direct Tennis UK'

REQUEST_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'
}

# A crawl that returns far fewer products than usual almost always means the
# site changed and a selector silently stopped matching, not that inventory
# actually dropped - fail loudly instead of quietly writing a near-empty
# run to Mongo, so it surfaces as a GitHub Actions failure email.
MIN_PRODUCTS_THRESHOLD = 50

# Direct Tennis doesn't expose a brand field on its category listing pages
# (only per-product detail pages do, via JSON-LD). Rather than pay for an
# extra page load per product, brand is best-effort guessed by matching the
# start of the product name against this list, harvested from the site's
# own brand logos and brand menu links.
KNOWN_BRANDS = sorted([
    '2XU', 'Adidas', 'Apacs', 'Ashaway', 'Asics', 'Babolat', 'Bullpadel', 'Carlton',
    'Craft', 'Dunlop', 'Ellesse', 'Fitness Mad', 'Forza', 'Head', 'K-Swiss', 'Kanso',
    'Karakal', 'Li-Ning', 'Lotto', 'Luxilon', 'McDavid', 'Merrell', 'Mizuno', 'Naked',
    'New Balance', 'Nike', 'Odlo', 'Orthosole', 'Osaka', 'Prince', 'Ronhill', 'Skechers',
    'Skins', 'Slazenger', 'Smell Well', 'Sorbothane', 'Tecnifibre', 'Under Armour',
    'Victor', 'Vulkan', 'Wilson', 'Yehlex', 'Yonex',
], key=len, reverse=True)


def guessBrand(productName):
    nameLower = productName.lower()
    for brand in KNOWN_BRANDS:
        brandLower = brand.lower()
        if nameLower == brandLower or nameLower.startswith(brandLower + ' '):
            return brand
    return ''


def stripBrand(productName, brand):
    if not brand or productName.lower() == brand.lower():
        return productName
    if productName.lower().startswith(brand.lower() + ' '):
        return productName[len(brand):].strip()
    return productName


def fetchSingleUnitPrice(productUrl):
    # The category grid only ever renders "From £X" for a product on a "buy
    # more, get a discounted price" quantity plan - X is the lowest per-unit
    # price across its bands (i.e. the bulk-buy price), not what one racket
    # costs, which understates it next to sources that only sell single units.
    # The grid's own markup never exposes the qty-1 price as a separate
    # element (it only exists pre-rendered into a hover popover's HTML-escaped
    # data-content attribute) - simpler and more robust to just re-fetch the
    # product's own detail page, which renders the same quantity/price table
    # as plain visible table rows, with "1" as the literal quantity-column
    # text for the single-unit row.
    try:
        response = requests.get(productUrl, headers=REQUEST_HEADERS, timeout=30)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        print(f"  couldn't fetch single-unit price from {productUrl} ({type(e).__name__}), keeping listing-page price")
        return None

    soup = BeautifulSoup(response.text, 'html.parser')
    for row in soup.select('div.price-bands table tr'):
        cells = row.find_all('td')
        if len(cells) >= 3 and cells[0].get_text(strip=True) == '1':
            return cells[2].get_text(strip=True).replace(' ', '')
    return None


class AtlasClient ():

   def __init__ (self, mongocnx, dbname):
       self.mongodb_client = MongoClient(mongocnx)
       self.database = self.mongodb_client[dbname]

   def ping (self):
       self.mongodb_client.admin.command('ping')

   def get_collection (self, collection_name):
       collection = self.database[collection_name]
       return collection

   def find (self, collection_name, filter = {}, limit=0):
       collection = self.database[collection_name]
       items = list(collection.find(filter=filter, limit=limit))
       return items

   def insert (self, collection_name, data = {}):
       collection = self.database[collection_name]
       x = collection.insert_many(data)


def createDriver():
    chrome_options = webdriver.ChromeOptions()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument('--remote-debugging-pipe')
    chrome_options.add_argument("enable-automation")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-extensions")
    chrome_options.add_argument("--dns-prefetch-disable")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--window-size=1920,1080")
    chrome_options.add_argument("--ignore-certificate-errors")
    chrome_options.add_argument("--ignore-ssl-errors")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--log-level=3")
    chrome_options.add_argument("enable-features=NetworkServiceInProcess")
    chrome_options.add_argument("disable-features=NetworkService")
    return webdriver.Chrome(options=chrome_options)


def safeGet(driver, url, maxRetries=3, retryDelay=5):
    # A single page navigation timing out or hiccupping shouldn't take the
    # whole crawl down with it - retry a few times before giving up.
    for attempt in range(maxRetries):
        try:
            driver.get(url)
            return
        except (TimeoutException, WebDriverException) as e:
            if attempt == maxRetries - 1:
                raise
            print(f"  navigation to {url} failed ({type(e).__name__}), retrying ({attempt + 1}/{maxRetries})...")
            time.sleep(retryDelay)


def goToNextPage(driver, maxRetries=3, retryDelay=3):
    # On the last page the Next button is gone from the DOM entirely (confirmed
    # live), so "no button" is the real end of the list. A button that's present
    # but fails to click is a genuine failure - treating that as "end of list"
    # too silently truncated categories mid-way and left their remaining
    # listings looking stale.
    for attempt in range(maxRetries):
        buttons = driver.find_elements(By.ID, 'btnNextTop')
        if not buttons:
            return False
        try:
            buttons[0].click()
            time.sleep(3)
            return True
        except WebDriverException as e:
            if attempt == maxRetries - 1:
                raise
            print(f"  next-page click failed ({type(e).__name__}), retrying ({attempt + 1}/{maxRetries})...")
            time.sleep(retryDelay)


def runCrawler():
    driver = createDriver()
    safeGet(driver, "https://www.directtennis.co.uk/tennis-rackets")

    # Anything that left a category incomplete or skipped entirely - the run
    # still saves what it did get, but then fails loudly at the end so it
    # surfaces as a GitHub Actions failure instead of quietly leaving gaps.
    problems = []

    df = pd.DataFrame(columns=['Product Name', 'Product Price', 'Old Price', 'Product Cat', 'Time Added', 'Source', 'Product URL', 'Brand'])
    menuitem = driver.find_elements(By.XPATH, '//a[@class="menu-item-title"]')

    for b in range(len(menuitem)):
        try:
            menuitem = driver.find_elements(By.XPATH, '//a[@class="menu-item-title"]')
            topbar = driver.find_elements(By.XPATH, '//a[@class="megamenu-header"]')
            menuitem_label = menuitem[b].text
            scrapetime = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

            for a in range(len(topbar)):
                try:
                    hover = ActionChains(driver).move_to_element(topbar[a])
                    hover.perform()
                    time.sleep(1)

                    menuitem[b].click()
                    time.sleep(1)
                    break
                except:
                    continue

            # menuitem_label is the specific brand/collection/filter link just clicked
            # (e.g. "Babolat"), not the actual product category. The page's own
            # breadcrumb ("Home > Tennis Rackets > Babolat") has the real category
            # as its second entry. Menu entries that aren't real category pages
            # (brand quick-filters, junior size filters) don't have this breadcrumb
            # level at all - falling back to menuitem_label for those just mislabels
            # products as a brand name or size filter instead of a category, so skip
            # them entirely rather than scrape them under a bogus category.
            breadcrumb_category = driver.find_elements(By.XPATH, '//div[@class="breadcrumb-content"]//ul/li[2]/a')
            if not breadcrumb_category:
                continue
            prodcat = breadcrumb_category[0].text

            product_names = []
            product_prices = []
            old_prices = []
            product_category = []
            time_added = []
            product_urls = []

            while True:
                # Extract every field from the same per-product container instead of
                # separate independent queries (name/price/old-price/url) - if any one
                # product's card is missing a sub-element (e.g. no old-price span),
                # independent queries return mismatched counts and the lists drift out
                # of alignment, crashing pd.DataFrame() with "All arrays must be of the
                # same length". Keying everything off one row guarantees they stay in sync.
                soup = BeautifulSoup(driver.page_source, 'html.parser')
                rows = soup.select('div.col-12.product-row')

                for row in rows:
                    name_tag = row.select_one('div.block-with-text')
                    price_tag = row.select_one('span.new-price')
                    old_price_tag = row.select_one('span.old-price')
                    url_tag = row.select_one('a.product-name')

                    price = price_tag.get_text(strip=True) if price_tag else ''
                    product_url = urljoin(driver.current_url, url_tag['href']) if url_tag and url_tag.has_attr('href') else ''

                    if price.startswith('From') and product_url:
                        singleUnitPrice = fetchSingleUnitPrice(product_url)
                        if singleUnitPrice:
                            price = singleUnitPrice

                    product_names.append(name_tag.get_text(strip=True) if name_tag else '')
                    product_prices.append(price)
                    old_prices.append(old_price_tag.get_text(strip=True) if old_price_tag else '')
                    product_category.append(prodcat)
                    time_added.append(scrapetime)
                    product_urls.append(product_url)

                try:
                    if not goToNextPage(driver):
                        break
                except WebDriverException as e:
                    # Keep the pages already scraped (they're valid) but flag
                    # the category as incomplete.
                    print(f"  pagination failed on item {b + 1} ({type(e).__name__}), keeping pages scraped so far")
                    problems.append(f"item {b + 1} ({prodcat}): pagination stopped early")
                    break

            product_brands = [guessBrand(name) for name in product_names]
            product_names = [stripBrand(name, brand) for name, brand in zip(product_names, product_brands)]

            dict = {'Product Name': product_names, 'Product Price': product_prices, 'Old Price': old_prices,
                    'Product Cat': product_category, 'Time Added': time_added, 'Product URL': product_urls,
                    'Brand': product_brands}
            df1 = pd.DataFrame(dict)
            df1['Source'] = SOURCE
            df1['listing_id'] = df1['Product URL'].apply(lambda url: makeListingId(SOURCE, url))
            data_dict = df1.to_dict(orient="records")

            if data_dict:
                atlas_client = AtlasClient(MONGOCNX, MONGODB_NAME)
                atlas_client.insert(MONGODB_COLLECTION, data_dict)

            df = pd.concat([df, df1])
            print(f"{b + 1} of {len(menuitem)} items scraped....")

            driver.execute_script("window.scrollTo(0, 0)")

        except InvalidSessionIdException:
            # The browser session itself died (e.g. Chrome crashed) - retrying
            # on the same dead session can't work, so recreate it entirely and
            # pick back up from the next menu item rather than losing the rest
            # of the run.
            print(f"  browser session died on item {b + 1} - restarting driver...")
            problems.append(f"item {b + 1}: browser session died, its products were not saved")
            try:
                driver.quit()
            except Exception:
                pass
            driver = createDriver()
            safeGet(driver, "https://www.directtennis.co.uk/tennis-rackets")
            menuitem = driver.find_elements(By.XPATH, '//a[@class="menu-item-title"]')
        except Exception as e:
            # Anything else (a selector that didn't match, a one-off timeout
            # safeGet's retries didn't cover, ...) - skip this one menu item
            # rather than losing every other category's data for it.
            print(f"  item {b + 1} failed ({type(e).__name__}: {e}), skipping...")
            problems.append(f"item {b + 1}: {type(e).__name__}: {e}")

    driver.quit()
    df.to_csv('../data/direct_tennis_products.csv', index=False)

    if len(df) < MIN_PRODUCTS_THRESHOLD:
        raise RuntimeError(
            f'{SOURCE}: only {len(df)} products scraped in total, expected at '
            f'least {MIN_PRODUCTS_THRESHOLD} - likely a broken selector, not a real inventory drop.'
        )

    if problems:
        raise RuntimeError(f'{SOURCE}: crawl finished with gaps - ' + '; '.join(problems))


if __name__ == '__main__':
    runCrawler()