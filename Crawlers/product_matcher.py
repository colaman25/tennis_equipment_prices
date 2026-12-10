import re
import uuid
from collections import Counter
from itertools import combinations

from pymongo import MongoClient, UpdateOne
from rapidfuzz import fuzz

import config
from data import loadLatestListings

MONGODB_NAME = 'tennis_prod'
MONGODB_MAPPING_COLLECTION = 'product_mapping'

# Direct Tennis's own URL slugs end in a short internal reference code (e.g.
# ".../adidas-adizero-ubersonic-5-mens-tennis-shoes-footwear-...-4D381") that
# stays the same across every menu path the same product happens to be
# reachable from (its main category, its court-type filter, its brand filter,
# ...) - confirmed live against production data: ~96% of Direct Tennis's
# listings share their code with at least one sibling listing under a
# *different* Product URL for the exact same product, no false collisions
# found across ~5,200 shared codes. listing_id is keyed off (Source, Product
# URL) though, so each menu path mints its own listing - and since
# findClusters below only ever compares listings *across* different sources,
# these same-source duplicates are never even considered for matching there.
# Pre-merging them by this code before the cross-source pass fixes that.
DIRECT_TENNIS_SOURCE = 'Direct Tennis UK'
DIRECT_TENNIS_SKU_PATTERN = re.compile(r'-([0-9A-Za-z]{2,6})$')


def directTennisSku(productUrl):
    match = DIRECT_TENNIS_SKU_PATTERN.search(productUrl)
    return match.group(1) if match else None

# rapidfuzz score is 0-100.
SIMILARITY_THRESHOLD = 85

# token_set_ratio scores a short generic name as a *perfect* match against any
# longer name that contains it (e.g. "Pure Drive" vs "Pure Drive Junior 26
# Gen 11 Tennis Racket - Blue" scores 100), because it only measures whether
# the shorter name's words are a subset of the longer one's - it's blind to
# the fact that the extra word is exactly what makes it a different, cheaper,
# different-audience racket. Confirmed against real mismatches in production
# data (Pure Drive/Junior, EZONE 98/Plus, CX 400/Tour). A pair is disqualified
# regardless of fuzzy score when one side has a word from one of these groups
# and the other side has none of that group's synonyms.
VARIANT_WORD_GROUPS = [
    {'junior', 'jr', 'kids', 'youth'},
    {'lite', 'superlite'},
    {'team'},
    {'tour'},
    {'plus'},
    {'pro'},
    # A listing for a 2-racket bundle is a different, differently-priced
    # purchase than a listing for a single racket, even when the rest of the
    # name is otherwise identical (e.g. "Pure Aero 98 Tennis Racket (Pair)"
    # vs "Pure Aero 98 Tennis Racket" - confirmed merged in production data).
    {'pair', 'duo', 'twin', 'two', 'pack', 'bundle', 'multipack'},
    # Signature-player edition - a genuinely different, differently-priced
    # racket from the base model it's named after, not just a wording
    # difference (e.g. "Pure Aero" vs "Pure Aero Rafa Origin ... [Frame Only]"
    # - confirmed merged in production data).
    {'rafa'},
]

# Version/generation markers ("V3.0", "V5", "Gen4", "Gen 11") - if both names
# carry one and they don't share any marker, they're different model
# generations described two ways, not the same racket.
VERSION_PATTERN = re.compile(r'\bv\s?\d+(?:\.\d+)?\b|\bgen\s?\d+\b')

# Bundle multipliers written as "x2"/"x3" rather than a word ("Pure Aero 98 x2
# Racket") - same bundle-vs-single concern as the word group above, just a
# different spelling the word group wouldn't catch.
BUNDLE_MULTIPLIER_PATTERN = re.compile(r'\bx\d+\b')

# Racket head sizes (sq in) - a bare name with no size at all is the line's
# flagship/default model, which is a different, specific racket from an
# explicitly larger/smaller head-size variant (e.g. "Pure Drive" vs "Pure
# Drive 107 Tennis Racket" - confirmed as distinct products in production
# data, not just a wording difference). Unlike VERSION_PATTERN below, this
# disqualifies even when only one side has a marker, since the common case
# is exactly that: one source omits the flagship's size, the other states a
# non-flagship size explicitly.
HEAD_SIZE_PATTERN = re.compile(r'\b(8[5-9]|9[0-9]|1[0-2][0-9]|13[0-7])\b')


def tokenize(name):
    # Keeps alphanumerics only, so a "+" (the Plus variant, written "Pure
    # Aero +" rather than "Pure Aero Plus" by some sources) would otherwise
    # vanish entirely rather than contributing a 'plus' token - silently
    # defeating the {'plus'} variant-word check below for every source that
    # spells it this way.
    return set(re.findall(r'[a-z0-9.]+', name.lower().replace('+', ' plus ')))


def isDisqualified(nameA, nameB):
    tokensA, tokensB = tokenize(nameA), tokenize(nameB)

    for group in VARIANT_WORD_GROUPS:
        if bool(tokensA & group) != bool(tokensB & group):
            return True

    versionsA = set(VERSION_PATTERN.findall(nameA.lower()))
    versionsB = set(VERSION_PATTERN.findall(nameB.lower()))
    if versionsA and versionsB and versionsA.isdisjoint(versionsB):
        return True

    hasBundleA = bool(BUNDLE_MULTIPLIER_PATTERN.search(nameA.lower()))
    hasBundleB = bool(BUNDLE_MULTIPLIER_PATTERN.search(nameB.lower()))
    if hasBundleA != hasBundleB:
        return True

    sizesA = set(HEAD_SIZE_PATTERN.findall(nameA))
    sizesB = set(HEAD_SIZE_PATTERN.findall(nameB))
    if sizesA != sizesB:
        return True

    return False


class UnionFind:
    def __init__(self, items):
        self.parent = {item: item for item in items}

    def find(self, item):
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, a, b):
        rootA, rootB = self.find(a), self.find(b)
        if rootA != rootB:
            self.parent[rootB] = rootA


def bestMatchesBetween(rowsA, rowsB):
    # For every item in A, the single highest-scoring item in B (not "anything
    # above threshold") - top-1 nearest neighbor, keyed by listing_id. Variant-
    # disqualified candidates are excluded before picking the best, not just
    # filtered after, so a real match sitting right there isn't shadowed by a
    # disqualified candidate that token_set_ratio happened to score higher.
    #
    # token_set_ratio scores a short name as a *perfect* 100 against any
    # longer name that fully contains its words, regardless of how many extra
    # words the longer one adds - so a generic name (e.g. "Pure Drive") often
    # ties at 100 against several genuinely different siblings (e.g. "Pure
    # Drive Tennis Racket" and "Pure Drive 107 Tennis Racket" alike). Ties are
    # broken by preferring the candidate with the fewest unexplained extra
    # words (smallest symmetric token difference) rather than leaving it to
    # max()'s arbitrary first-match behaviour, which was silently picking the
    # wrong sibling and starving out real matches - confirmed against
    # production data (e.g. "Pure Drive Tennis Racket" <-> "Pure Drive" was
    # failing to match because of this).
    best = {}
    for a in rowsA:
        candidates = [
            (b['listing_id'], fuzz.token_set_ratio(a['Product Name'], b['Product Name']),
             len(tokenize(a['Product Name']) ^ tokenize(b['Product Name'])))
            for b in rowsB
            if not isDisqualified(a['Product Name'], b['Product Name'])
        ]
        if candidates:
            bId, score, _ = max(candidates, key=lambda c: (c[1], -c[2]))
            best[a['listing_id']] = (bId, score)
    return best


def findClusters(df):
    uf = UnionFind(df['listing_id'].tolist())

    # Direct Tennis-only pre-merge - see DIRECT_TENNIS_SKU_PATTERN above. Brand
    # is required (not category) since some of these duplicate URLs come from
    # a stale pre-breadcrumb-validation crawl with no category recorded at all,
    # and that shouldn't stop them joining their sibling listings' cluster.
    directTennis = df[df['Source'] == DIRECT_TENNIS_SOURCE].copy()
    directTennis = directTennis[directTennis['Brand'].fillna('') != '']
    directTennis['sku'] = directTennis['Product URL'].apply(directTennisSku)
    directTennis = directTennis[directTennis['sku'].notna()]
    for _, group in directTennis.groupby(['Brand', 'sku']):
        ids = group['listing_id'].tolist()
        for listing_id in ids[1:]:
            uf.union(ids[0], listing_id)

    # Plain "above threshold, then transitively merge" chains false positives
    # together through generic shared words (e.g. a giant "Babolat Tennis
    # Rackets" cluster wrongly merging Junior/Pure Strike/Pure Drive/Ballfighter
    # rackets just because they share words like "Junior" or "Drive"). Instead,
    # for each pair of sources within a block, only match a listing to its
    # single best counterpart, and only keep the match if it's *mutual* - A's
    # best match in the other source is B, and B's best match back is A. This
    # "stable pairing" is far more conservative and doesn't chain.
    matchable = df[(df['Brand'].fillna('') != '') & (df['Product Cat'].fillna('') != '')]
    for (brand, category), group in matchable.groupby(['Brand', 'Product Cat']):
        sources = group['Source'].unique()
        if len(sources) < 2:
            continue

        for source_a, source_b in combinations(sources, 2):
            rowsA = group[group['Source'] == source_a][['listing_id', 'Product Name']].to_dict('records')
            rowsB = group[group['Source'] == source_b][['listing_id', 'Product Name']].to_dict('records')
            if not rowsA or not rowsB:
                continue

            bestFromA = bestMatchesBetween(rowsA, rowsB)
            bestFromB = bestMatchesBetween(rowsB, rowsA)

            for aId, (bId, score) in bestFromA.items():
                if score < SIMILARITY_THRESHOLD:
                    continue
                mutual = bestFromB.get(bId)
                if mutual and mutual[0] == aId:
                    uf.union(aId, bId)

    clusters = {}
    for listing_id in df['listing_id']:
        root = uf.find(listing_id)
        clusters.setdefault(root, []).append(listing_id)

    return list(clusters.values())


def loadExistingMapping():
    client = MongoClient(config.mongo_cnx_string)
    collection = client[MONGODB_NAME][MONGODB_MAPPING_COLLECTION]
    return {doc['listing_id']: doc['product_id']
            for doc in collection.find({}, {'_id': 0, 'listing_id': 1, 'product_id': 1})}


def resolveProductIds(clusters, existingMapping):
    # product_id must be sticky across runs - it can't be derived from current
    # cluster membership (e.g. hash of sorted members), because membership
    # changes every time a new listing joins an existing group, which would
    # mint a new id for every listing already in it. Instead: reuse whatever
    # id(s) the cluster's members already had, and only mint a fresh one when
    # none of them have ever been assigned one before.
    mapping = {}
    claimedIds = set()

    for members in clusters:
        priorIds = {existingMapping[m] for m in members if m in existingMapping}
        availableIds = priorIds - claimedIds

        if not availableIds:
            # Either no member had a prior id, or every prior id this cluster
            # could reuse was already claimed by an earlier cluster processed
            # in this same run - the latter happens when a group that used to
            # be one (mis-)matched cluster has since split into several (e.g.
            # a false-positive match got fixed): every fragment still shares
            # that one old id, so only the first fragment gets to keep it -
            # the rest need a fresh id or they'd all collide back onto it.
            productId = uuid.uuid4().hex[:12]
        elif len(availableIds) == 1:
            productId = next(iter(availableIds))
        else:
            # Members disagree - two previously-separate products are now
            # judged the same. Keep the lowest id deterministically and note it.
            productId = min(availableIds)
            print(f"  merging previously-distinct products {sorted(availableIds)} into {productId}")

        claimedIds.add(productId)
        for listing_id in members:
            mapping[listing_id] = productId

    return mapping


def matchProducts():
    # One row per listing_id (every distinct real-world listing), computed
    # server-side by MongoDB - not loadProducts()'s view (built for the
    # Streamlit display), which collapses any product that already has
    # multiple listings down to just its single latest-crawled row, which
    # would make re-matching structurally blind to every other member of an
    # existing cluster and unable to ever reconsider it.
    df = loadLatestListings()
    clusters = findClusters(df)
    existingMapping = loadExistingMapping()
    return resolveProductIds(clusters, existingMapping)


def saveMapping(mapping):
    client = MongoClient(config.mongo_cnx_string)
    collection = client[MONGODB_NAME][MONGODB_MAPPING_COLLECTION]
    collection.create_index('listing_id', unique=True)
    operations = [
        UpdateOne({'listing_id': listing_id}, {'$set': {'product_id': product_id}}, upsert=True)
        for listing_id, product_id in mapping.items()
    ]
    if operations:
        collection.bulk_write(operations, ordered=False)


if __name__ == '__main__':
    mapping = matchProducts()
    saveMapping(mapping)

    cluster_sizes = Counter(mapping.values())
    num_multi_listing = sum(1 for size in cluster_sizes.values() if size > 1)
    print(f"{len(mapping)} listings matched into {len(cluster_sizes)} products "
          f"({num_multi_listing} products span more than one listing)")
