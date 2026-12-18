import hashlib
import re

import numpy as np
import pandas as pd
import requests
import streamlit as st
from pymongo import MongoClient

import config

MONGODB_NAME = 'tennis_prod'
MONGODB_COLLECTION = 'tennisprod'
MONGODB_MAPPING_COLLECTION = 'product_mapping'
MONGODB_EMBEDDINGS_COLLECTION = 'product_embeddings'

# A listing counts as live if it was seen within this many days of its own
# source's most recent crawl (not "today" - sources aren't crawled on a shared
# schedule). Two weekly crawls of grace, so one partial crawl can't hide
# products that are still on sale.
LIVE_WITHIN_DAYS = 14

# voyage-4-lite specifically - confirmed via live testing to perform as well
# or better than the other candidates tried (voyage-3.5-lite, voyage-4-large)
# on this catalog, and free where voyage-3.5-lite is not. Query embeddings and
# stored product embeddings must always come from the same model and
# dimension - they're not comparable across models - so this constant is the
# single source of truth both generate_embeddings.py and the app import.
VOYAGE_MODEL = 'voyage-4-lite'
EMBEDDING_DIMENSIONS = 256


def parsePrice(value):
    if not isinstance(value, str):
        return None
    match = re.search(r'[\d.]+', value.replace(',', ''))
    return float(match.group()) if match else None


def previousRunCount(source, prodcat):
    # How many listings the previous crawl captured for this source + category
    # (every row of one category run shares a single Time Added), so a crawler
    # can compare its new count against it before inserting. Only valid for
    # sources that stamp one Time Added per category run - not Direct Tennis,
    # which stamps one per menu item.
    collection = MongoClient(config.mongo_cnx_string)[MONGODB_NAME][MONGODB_COLLECTION]
    latest = collection.find_one({'Source': source, 'Product Cat': prodcat}, {'Time Added': 1},
                                 sort=[('Time Added', -1)])
    if not latest:
        return 0
    return collection.count_documents({'Source': source, 'Product Cat': prodcat,
                                       'Time Added': latest['Time Added']})


def makeListingId(source, productUrl):
    # Stable id for one retailer's specific listing - same (Source, Product URL)
    # always hashes to the same id, so it stays consistent across re-crawls of
    # the same product even though each crawl inserts a fresh Mongo document.
    return hashlib.md5(f'{source}|{productUrl}'.encode()).hexdigest()[:12]


# Each retailer's own catalog capitalizes brand names differently (e.g. "Head"
# vs "HEAD", "Asics" vs "ASICS") - confirmed via a live audit of every distinct
# Brand value in production. Normalizing here (not per-crawler) fixes it for
# every source at once, and - since product_matcher.py blocks candidate
# matches by (Brand, Product Cat) - also stops a case mismatch from silently
# hiding an otherwise-correct cross-source match in two different blocks.
BRAND_CASE_MAP = {
    'adidas': 'Adidas',
    'asics': 'Asics',
    'head': 'Head',
    'nox': 'Nox',
    'on': 'On',
    'lucky in love': 'Lucky In Love',
}


def normalizeBrand(brand):
    if not isinstance(brand, str) or not brand.strip():
        return brand
    stripped = brand.strip()
    return BRAND_CASE_MAP.get(stripped.lower(), stripped)


def embedTexts(texts):
    # Voyage caps a single batchEmbedContents-equivalent call well above what
    # we need per call here, but chunk defensively anyway - confirmed live
    # that 100-128 texts per request works reliably.
    url = 'https://api.voyageai.com/v1/embeddings'
    headers = {'Authorization': f'Bearer {config.voyage_api_key}', 'Content-Type': 'application/json'}
    allEmbeddings = []
    for i in range(0, len(texts), 100):
        chunk = texts[i:i + 100]
        response = requests.post(url, headers=headers, json={
            'input': chunk, 'model': VOYAGE_MODEL, 'output_dimension': EMBEDDING_DIMENSIONS,
        }, timeout=60)
        response.raise_for_status()
        allEmbeddings.extend([d['embedding'] for d in response.json()['data']])
    return np.array(allEmbeddings)


@st.cache_data(ttl=3600)
def loadProductMapping():
    # listing_id -> product_id, produced offline by product_matcher.py. Not
    # every listing is necessarily in here yet (e.g. crawled after the last
    # matcher run), so callers should fall back to listing_id for anything missing.
    client = MongoClient(config.mongo_cnx_string)
    collection = client[MONGODB_NAME][MONGODB_MAPPING_COLLECTION]
    return {doc['listing_id']: doc['product_id']
            for doc in collection.find({}, {'_id': 0, 'listing_id': 1, 'product_id': 1})}


@st.cache_data(ttl=3600)
def loadSourceLastCrawled():
    # Most recent crawl timestamp per source, computed server-side - cheap
    # enough to use from the Product Detail page, which deliberately avoids
    # loading the full listings table.
    client = MongoClient(config.mongo_cnx_string)
    collection = client[MONGODB_NAME][MONGODB_COLLECTION]
    pipeline = [{'$group': {'_id': '$Source', 'last': {'$max': '$Time Added'}}}]
    return {doc['_id']: pd.Timestamp(doc['last']) for doc in collection.aggregate(pipeline)}


def _addDerivedColumns(df):
    # Older Direct Tennis crawls stored "From £X" (the lowest quantity-band
    # price) as the price text - strip the prefix so every price displays as
    # just the currency amount, including rows already in Mongo history.
    df['Product Price'] = df['Product Price'].str.replace(r'^\s*From\s*', '', regex=True)
    df['Price (numeric)'] = df['Product Price'].apply(parsePrice)
    df['Brand'] = df['Brand'].apply(normalizeBrand)
    df['Time Added'] = pd.to_datetime(df['Time Added'])
    # Only meaningful on a listing's *latest* row (older history rows are
    # naturally "behind" their source's latest crawl) - callers that care
    # (loadProducts, the Product Detail page) look at latest rows only.
    lastCrawled = df['Source'].map(loadSourceLastCrawled())
    df['Is Live'] = (lastCrawled - df['Time Added']).dt.days < LIVE_WITHIN_DAYS
    # Vectorized equivalent of makeListingId(Source, Product URL) applied to
    # every row - df.apply(..., axis=1) would rebuild a full row object for
    # each of the ~26k+ rows just to read two columns out of it, which is the
    # actual bottleneck (not the hashing). Concatenating the two columns as a
    # single Series operation first, then only looping per-element for the
    # part that can't be vectorized (the MD5 hash itself), skips that cost.
    df['listing_id'] = (df['Source'] + '|' + df['Product URL']).map(
        lambda combined: hashlib.md5(combined.encode()).hexdigest()[:12]
    )

    # product_id identifies the real-world product, which can span multiple
    # listings across sources (e.g. the same racket sold by both Direct Tennis
    # and Tennis Nuts) - see product_matcher.py for how that mapping is built.
    # Listings not yet covered by it (e.g. crawled after the last matcher run)
    # fall back to being their own product, same as before.
    productMapping = loadProductMapping()
    df['product_id'] = df['listing_id'].map(productMapping).fillna(df['listing_id'])
    return df


@st.cache_data(ttl=3600)
def loadLatestListings():
    # One row per listing (its most recent crawl only), computed server-side
    # by MongoDB instead of pulling the full multi-month history into memory.
    # Time Added is stored as a 'YYYY-MM-DD HH:MM:SS' string, which sorts
    # chronologically as plain text, so a string sort here is correct.
    client = MongoClient(config.mongo_cnx_string)
    collection = client[MONGODB_NAME][MONGODB_COLLECTION]
    # $top sorts within each group only (bounded by that listing's own crawl
    # count), not the whole collection - a preceding $sort stage over all
    # 200k+ documents hits Atlas's shared-tier limit (sorts that spill to disk
    # aren't allowed on M0) and fails outright, even with allowDiskUse=True.
    pipeline = [
        {'$group': {
            '_id': {'Source': '$Source', 'Product URL': '$Product URL'},
            'doc': {'$top': {'sortBy': {'Time Added': -1}, 'output': '$$ROOT'}},
        }},
        {'$replaceRoot': {'newRoot': '$doc'}},
        {'$project': {'_id': 0}},
    ]
    df = pd.DataFrame(list(collection.aggregate(pipeline)))
    return _addDerivedColumns(df)


@st.cache_data(ttl=3600)
def loadProductHistory(product_id):
    # Full multi-crawl history for one product only, queried directly by its
    # listing_id(s) instead of loading the entire collection just to filter
    # down to one product in pandas afterward - which is what pushed memory
    # past Render's 512MB limit whenever the Product Detail page was visited.
    # Requires every document to carry a 'listing_id' field (crawlers write
    # this going forward; pre-existing documents need the one-time backfill).
    mapping = loadProductMapping()
    listingIds = [lid for lid, pid in mapping.items() if pid == product_id]
    if not listingIds:
        # Not in product_mapping yet (e.g. crawled after the last matcher
        # run) - the fallback elsewhere is "product_id defaults to its own
        # listing_id", so treat the id itself as the listing_id to look up.
        listingIds = [product_id]

    client = MongoClient(config.mongo_cnx_string)
    collection = client[MONGODB_NAME][MONGODB_COLLECTION]
    df = pd.DataFrame(list(collection.find({'listing_id': {'$in': listingIds}}, {'_id': 0})))
    if df.empty:
        return df
    return _addDerivedColumns(df)


@st.cache_data(ttl=3600)
def loadProducts():
    # Only live listings - one no longer on its retailer's site would show up
    # here with a dead link and a stale price. A product stays visible as long
    # as any one of its listings is live.
    df = loadLatestListings()
    df = df[df['Is Live']].sort_values('Time Added').drop_duplicates(subset=['product_id'], keep='last')
    return df


@st.cache_data(ttl=3600)
def loadStaleListings(staleDays=14):
    # A listing whose own last-seen crawl date has fallen well behind its
    # source's most recent crawl is presumed delisted or moved (e.g. the
    # retailer changed its URL) - see the discussion in product_matcher.py
    # about why this isn't auto-resolved: flagging for manual review is safer
    # than guessing. Threshold is relative to each source's own latest crawl,
    # not "today", since sources aren't crawled on a shared schedule.
    df = loadLatestListings()

    perListing = df.rename(columns={'Time Added': 'Last Seen'})[
        ['listing_id', 'Product Name', 'Brand', 'Product Cat', 'Source', 'Product URL', 'product_id', 'Last Seen']
    ]

    latestPerSource = df.groupby('Source')['Time Added'].max().rename('Source Last Crawled')
    perListing = perListing.merge(latestPerSource, on='Source', how='left')

    perListing['Days Since Last Seen'] = (perListing['Source Last Crawled'] - perListing['Last Seen']).dt.days
    stale = perListing[perListing['Days Since Last Seen'] >= staleDays]
    return stale.sort_values('Days Since Last Seen', ascending=False)


@st.cache_data(ttl=3600)
def loadProductEmbeddings():
    # Precomputed by generate_embeddings.py (run weekly after product_matcher.py)
    # - the app never generates product embeddings itself, only the query's.
    client = MongoClient(config.mongo_cnx_string)
    collection = client[MONGODB_NAME][MONGODB_EMBEDDINGS_COLLECTION]

    # Streamed straight into a preallocated array instead of list(collection.find(...))
    # - that materializes every document's embedding as a list of 256 boxed Python
    # floats *all at once* (~30k products * 256 floats * 32 bytes/boxed-float is a
    # ~250MB spike on top of the final array itself) before it can even be converted
    # to numpy, which was blowing Render's 512MB limit. This way only one product's
    # embedding is ever boxed at a time.
    count = collection.estimated_document_count()
    productIds = [None] * count
    embeddings = np.empty((count, EMBEDDING_DIMENSIONS), dtype=np.float32)
    n = 0
    for doc in collection.find({}, {'_id': 0, 'product_id': 1, 'embedding': 1}):
        productIds[n] = doc['product_id']
        # Stored as raw float32 bytes (1KB/product vs ~3.3KB as a BSON double
        # array); the list branch only covers docs not yet migrated by
        # migrate_embeddings_to_binary.py and can go once that has been run.
        stored = doc['embedding']
        embeddings[n] = np.frombuffer(stored, dtype=np.float32) if isinstance(stored, bytes) else stored
        n += 1
    return productIds[:n], embeddings[:n]


@st.cache_data(ttl=3600)
def semanticSearchProductIds(query, topN=200):
    # Ranks every product with a precomputed embedding by similarity to the
    # query and returns the top N product_ids, best match first. Cached by
    # query text so re-searching the same term (including by a different
    # visitor within the cache window) doesn't re-call the embedding API.
    productIds, embeddings = loadProductEmbeddings()
    if not productIds:
        return []

    queryEmbedding = embedTexts([query])[0]
    queryNorm = queryEmbedding / np.linalg.norm(queryEmbedding)
    # Avoid ever materializing a normalized copy of the full embeddings matrix
    # (same size as `embeddings` itself, so a second full copy in memory at
    # once) - only the query needs normalizing; dividing the raw dot products
    # by the matrix's per-row norms afterward is mathematically identical and
    # only ever allocates small, N-length arrays instead.
    dotProducts = embeddings @ queryNorm
    matrixNorms = np.linalg.norm(embeddings, axis=1)
    similarities = dotProducts / matrixNorms

    order = np.argsort(-similarities)[:topN]
    return [productIds[i] for i in order]
