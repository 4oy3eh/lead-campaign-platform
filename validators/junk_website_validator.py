"""Validator: rejects companies whose website is a directory, aggregator, or large chain."""
from urllib.parse import urlparse
from validators.base_validator import BaseValidator, ValidationResult

# Base domains matched regardless of TLD suffix.
# e.g. 'tripadvisor' blocks tripadvisor.de, .com, .fr, .it, etc.
#
# SAFETY RULE: only include names that are unambiguously a known brand/platform.
# Avoid short common words that could be a real SME domain (e.g. 'kakao' is
# German for "cocoa" → many cafés / shops; 'daum' is a German surname).
# Those go into JUNK_EXACT_DOMAINS instead.
JUNK_BASE_DOMAINS: set[str] = {
    # ── Travel & restaurant directories ────────────────────────────────────
    'tripadvisor', 'yelp', 'foursquare', 'zomato', 'opentable', 'thefork',
    'booking', 'hotels', 'expedia', 'airbnb', 'hostelworld',
    'holidaycheck', 'trivago', 'kayak', 'skyscanner', 'hrs',

    # ── Social media ────────────────────────────────────────────────────────
    # NOTE: 'x' and 'ok' are NOT here — too short/generic → JUNK_EXACT_DOMAINS
    'facebook', 'instagram', 'twitter', 'linkedin', 'xing',
    'tiktok', 'youtube', 'pinterest', 'snapchat', 'telegram',
    'vkontakte', 'odnoklassniki',
    # Chinese social
    'weibo', 'wechat', 'douyin', 'kuaishou', 'zhihu', 'baidu',
    # Korean social
    'naver', 'nate',

    # ── Knowledge / encyclopaedia ───────────────────────────────────────────
    'wikipedia', 'wikidata', 'wikimedia',

    # ── E-commerce marketplaces ─────────────────────────────────────────────
    'amazon', 'ebay', 'etsy', 'otto', 'zalando', 'kaufland', 'idealo',
    'aliexpress', 'alibaba', 'taobao', 'tmall', 'jd', 'pinduoduo',
    'tokopedia', 'bukalapak', 'shopee', 'lazada',   # SE Asia
    'flipkart', 'snapdeal', 'myntra',               # India
    'mercadolibre', 'americanas',                   # LatAm
    'ozon', 'wildberries', 'avito',                 # Russia/CIS

    # ── Search engines / maps ──────────────────────────────────────────────
    'google', 'bing', 'yahoo', 'yandex', 'openstreetmap', 'maps',
    'duckduckgo', 'baidu',

    # ── Global review / rating platforms ──────────────────────────────────
    'trustpilot', 'glassdoor', 'golocal', 'restaurantguru',
    'ekomi', 'provenexpert',

    # ── Global job portals ─────────────────────────────────────────────────
    'indeed', 'monster', 'stepstone', 'jobware', 'arbeitsagentur',

    # ── Global business info / corporate registries ────────────────────────
    'crunchbase', 'angellist', 'pitchbook', 'dnb',
    'kompany', 'northdata', 'creditreform', 'europages', 'kompass',
    'wlw', 'hotfrog', 'brownbook', 'fyple', 'showmelocal', 'ezlocal',
    'merchantcircle', 'citysearch', 'localstack',

    # ── Global food delivery ───────────────────────────────────────────────
    'grubhub', 'doordash', 'ubereats', 'deliveroo', 'menulog',
    'lieferando', 'lieferheld', 'mjam', 'foodpanda',

    # ── Global classifieds ─────────────────────────────────────────────────
    'olx', 'craigslist',

    # ════════════════════════════════════════════════════════════════════════
    # GERMANY
    # ════════════════════════════════════════════════════════════════════════
    'gelbeseiten', 'dasoertliche', 'klicktel', 'meinestadt',
    'stadtbranchenbuch', 'cylex', 'firmenwissen',
    'branchenbuch', '11880', 'herold', 'locanto', 'yelu',
    'onlinestreet', 'genialokal', 'kaufda', 'werkenntdenbesten',
    # Healthcare DE
    'ihreapotheken', 'doctolib', 'jameda', 'arztempfehlung', 'sanego',
    # Review DE
    'kununu',
    # Price comparison DE
    'check24', 'verivox', 'preisvergleich',

    # ════════════════════════════════════════════════════════════════════════
    # AUSTRIA
    # ════════════════════════════════════════════════════════════════════════
    'wko',       # wko.at — Austrian Chamber of Commerce directory
    'firmen',    # firmen.at

    # ════════════════════════════════════════════════════════════════════════
    # SWITZERLAND
    # ════════════════════════════════════════════════════════════════════════
    'local',     # local.ch — Swiss directory (also local.de = German directory)
    'search',    # search.ch — Swiss directory (also search.de = German directory)
    'moneyhouse', 'zefix',  # CH corporate registries

    # ════════════════════════════════════════════════════════════════════════
    # FRANCE
    # ════════════════════════════════════════════════════════════════════════
    'pagesjaunes', 'societe', 'infogreffe', 'pappers', 'verif',
    'infobel', 'manageo', 'sfrdirectory', 'pagesblanches',

    # ════════════════════════════════════════════════════════════════════════
    # BENELUX — Netherlands / Belgium
    # ════════════════════════════════════════════════════════════════════════
    'detelefoongids', 'goudengids', 'bedrijvengids', 'telefoongids',
    'startpagina', 'dutchcompany',

    # ════════════════════════════════════════════════════════════════════════
    # UK / IRELAND
    # ════════════════════════════════════════════════════════════════════════
    'yell', 'thomsonlocal', 'scoot', 'ufindus', 'approved',
    'checkatrade', 'ratedpeople', 'trustatrader', 'freeindex',

    # ════════════════════════════════════════════════════════════════════════
    # SPAIN / PORTUGAL / LATIN AMERICA
    # ════════════════════════════════════════════════════════════════════════
    'paginasamarillas', 'einforma', 'axesor', 'infoempresas',
    'telelistas', 'apontador',          # Brazil
    'seccionamarilla',                  # Mexico
    'guialocal',                        # Argentina

    # ════════════════════════════════════════════════════════════════════════
    # ITALY
    # ════════════════════════════════════════════════════════════════════════
    'paginegialle', 'tuttitalia', 'infobel',

    # ════════════════════════════════════════════════════════════════════════
    # SCANDINAVIA
    # ════════════════════════════════════════════════════════════════════════
    'gulesider', 'krak', 'eniro', 'hitta',  # NO/DK/SE directories
    'fonecta', 'finder',                     # Finland

    # ════════════════════════════════════════════════════════════════════════
    # EASTERN EUROPE
    # ════════════════════════════════════════════════════════════════════════
    # Poland
    'panoramafirm', 'targeo', 'aleo', 'firmy', 'zumi',
    # Czech / Slovak — NOTE: 'heureka' is also a Czech word but primary usage
    #   is the Heureka.cz price-comparison platform. Added as base safely.
    'zlatestranky', 'heureka', 'zbozi',
    # Hungary
    'arany', 'ceginfo', 'cegvezetokereso',
    # Romania — also a popular German BPO / call-center destination
    'paginiaurii', 'afaceri', 'bizoo', 'publi24', 'anuntul', 'imobiliare',
    # Bulgaria
    'goldenpages', 'bgmenu', 'bazar', 'olia',
    # Russia / CIS
    '2gis', 'zoon', 'flamp', 'orgpage',

    # ════════════════════════════════════════════════════════════════════════
    # BALKANS — key German call-center / nearshore region
    # German-language BPO hubs: Serbia, Croatia, Bosnia, Slovenia, MK, ME, AL
    # ════════════════════════════════════════════════════════════════════════
    # Serbia (RS) — classifieds & directories
    'halo',          # halo.rs — biggest Serbian classifieds
    'kupindo',       # kupindo.com — Serbian marketplace
    'infostud',      # infostud.com — Serbian job & biz portal
    'mojaoglasna',   # mojaoglasna.rs
    # Croatia (HR)
    'njuskalo',      # njuskalo.hr — biggest Croatian classifieds
    'oglasnik',      # oglasnik.hr
    'plave-stranice', # plave-stranice.hr — Croatian Blue Pages
    'zute-stranice', # Croatian Yellow Pages
    # Bosnia (BA)
    'oglas',         # oglas.ba / oglas.me / oglas.mk — used across Balkans
    # Slovenia (SI) — also used as proxy for German-speaking Balkans contact
    'bolha',         # bolha.com — biggest Slovenian classifieds
    'bizi',          # bizi.si — Slovenian business directory
    # North Macedonia (MK)
    'pazar3',        # pazar3.mk — biggest MK classifieds
    # Montenegro (ME)
    'oglasi',        # oglasi.me
    # Albania / Kosovo
    'njoftime',      # njoftime.com — Albanian classifieds
    'merrjep',       # merrjep.com — Albanian/Kosovo marketplace
    # Pan-Balkan
    'nekretnine',    # nekretnine.net/.rs/.hr/.ba
    'nepremicnine',  # nepremicnine.net — Slovenian real estate

    # ════════════════════════════════════════════════════════════════════════
    # TURKEY — #1 German-speaking nearshore BPO country (~5k native German
    # speakers in call centers; large German-Turkish diaspora community)
    # ════════════════════════════════════════════════════════════════════════
    'sahibinden', 'hepsiburada', 'gittigidiyor', 'trendyol', 'n11',
    'ciceksepeti',   # Turkish marketplace

    # ════════════════════════════════════════════════════════════════════════
    # MOROCCO / TUNISIA / EGYPT — German-language BPO offshore belt
    # Morocco & Tunisia: major destinations for German call-center outsourcing
    # ════════════════════════════════════════════════════════════════════════
    # Morocco (MA)
    'avito',         # avito.ma — Moroccan classifieds (≠ avito.ru, same base)
    'marocannonces', # marocannonces.com
    'rekrute',       # rekrute.com — Moroccan job / biz portal
    # Tunisia (TN)
    'tayara',        # tayara.tn — biggest Tunisian classifieds
    'tunisie-annonce', # tunisie-annonce.com
    # Egypt (EG)
    'waseet',        # waseet.net — Egyptian classifieds
    'aqarmap',       # aqarmap.com — Egyptian property/classifieds

    # ════════════════════════════════════════════════════════════════════════
    # MIDDLE EAST / UAE
    # ════════════════════════════════════════════════════════════════════════
    'dubizzle', 'bayut', 'yallalist', 'propertyfinder',

    # ════════════════════════════════════════════════════════════════════════
    # INDIA
    # ════════════════════════════════════════════════════════════════════════
    'justdial', 'sulekha', 'indiamart', 'tradeindia', 'exportersindia',

    # ════════════════════════════════════════════════════════════════════════
    # JAPAN
    # ════════════════════════════════════════════════════════════════════════
    'hotpepper', 'tabelog', 'gurunavi', 'ekiten', 'kakaku', 'jalan',

    # ════════════════════════════════════════════════════════════════════════
    # SOUTH KOREA
    # ════════════════════════════════════════════════════════════════════════
    'coupang', 'gmarket', 'eleventh',   # 11th Street = eleventh.co.kr
    'danawa',                           # Korean price comparison

    # ════════════════════════════════════════════════════════════════════════
    # CHINA / HK / TAIWAN
    # ════════════════════════════════════════════════════════════════════════
    'dianping', 'meituan', 'eleme', 'ctrip', 'qunar', 'ganji',

    # ════════════════════════════════════════════════════════════════════════
    # SOUTH-EAST ASIA (SG / TH / VN / MY / ID / PH)
    # ════════════════════════════════════════════════════════════════════════
    'carousell', 'mudah', 'iproperty', 'chotot', 'muaban',
    'sanook', 'kapook',

    # ════════════════════════════════════════════════════════════════════════
    # CANADA
    # ════════════════════════════════════════════════════════════════════════
    'canada411', 'canpages',

    # ════════════════════════════════════════════════════════════════════════
    # USA-specific (beyond global ones above)
    # ════════════════════════════════════════════════════════════════════════
    'yellowpages', 'whitepages', 'manta', 'bbb', 'angieslist',
    'thumbtack', 'homeadvisor', 'angi', 'chamberofcommerce',
    'superpages', 'dexknows', 'mapquest', 'n49',
    'yellowbook', 'finduslocal',

    # ════════════════════════════════════════════════════════════════════════
    # AUSTRALIA / NEW ZEALAND
    # ════════════════════════════════════════════════════════════════════════
    'yellowpages', 'truelocal', 'localsearch', 'startlocal',
    'hotfrog', 'bloo', 'womo',
}

# Exact domain+TLD combos that should be blocked for a specific TLD only.
# Use these for names that are too short/generic for safe base-domain matching,
# or for well-known brands where we only want to block ONE specific TLD.
JUNK_EXACT_DOMAINS: set[str] = {
    'maps.google.com',
    'play.google.com',
    'apps.apple.com',
    'sites.google.com',
    'web.archive.org',
    'web2.cylex.de',
    'de.restaurantguru.com',
    'linktr.ee',
    'firmeneintrag.creditreform.de',
    # Social subdomains
    'web.whatsapp.com',
    'fr.mail.yahoo.com',
    # Microsoft
    'apps.microsoft.com',
    'support.microsoft.com',
    # Short/generic names — only block the known junk TLD, not all TLDs
    'x.com',           # Twitter (too short to add as base: x.de could be real)
    'ok.ru',           # Odnoklassniki (ok.de could be a real SME)
    'vk.com',          # VKontakte (vk.de could be real)
    'kakao.com',       # Kakao (Korean portal; 'kakao' = German word for cocoa)
    'daum.net',        # Daum (Korean portal; 'daum' = German surname)
    'hh.ru',           # HeadHunter Russian job portal
    'qq.com',          # Tencent QQ (qq.de could be real)
    'seznam.cz',       # Czech search engine (seznam.de could be real)
}

# Large retail / bank / hotel / gas-station CHAINS.
# These are not SMEs — block by exact domain.tld to avoid over-blocking.
# Cross-country safety: exact match means tesco.com does NOT block tesco.de.
JUNK_CHAIN_EXACT: set[str] = {
    # ════════════════════════════════════════════════════════════════════════
    # GERMANY — retail
    # ════════════════════════════════════════════════════════════════════════
    'netto-online.de', 'aldi-nord.de', 'filialen.aldi-sued.de',
    'rossmann.de', 'edeka.de', 'rewe.de', 'lidl.de',
    'filiale.kaufland.de', 'penny.de', 'netto.de', 'norma-online.de',
    'dm.de', 'mediamarkt.de', 'mueller.de', 'tedi.com', 'stores.tedi.com',
    'kik.de', 'takko.com', 'nkd.com', 'fressnapf.de', 'futterhaus.de',
    'woolworth.de', 'metro.de', 'globus.de', 'poco.de', 'roller.de',
    'medimax.de', 'expert.de', 'ep.de', 'euronics.de', 'saturn.de',
    'budni.de', 'fielmann.de', 'apollo.de', 'filialen.apollo.de',
    'kind.com', 'geers.de', 'standorte.geers.de', 'amplifon.com',
    'prooptik.de', 'klier.de', 'mcpaper.de',
    'toom.de', 'toom-baumarkt.de', 'bauhaus.info', 'hornbach.de',
    'hagebau.de', 'hellweg.de', 'sonderpreis-baumarkt.de',
    'markt.sonderpreis-baumarkt.de', 'tedox.de', 'dehner.de',
    'jysk.de', 'daenischesbettenlager.de', 'moebel-boss.de',
    'porta.de', 'sconto.de', 'hoeffner.de', 'opti-wohnwelt.de',
    'hammer-heimtex.de', 'hammer-zuhause.de', 'matratzen-concord.de',
    'matratzen-concord-filialen.de', 'nanu-nana.de', 'action.com',
    'pfennigpfeiffer.de', 'thomas-philipps.de', 'jawoll.de',
    'repo-markt.de', 'mac-geiz.de', 'diska.de', 'nahkauf.de',
    'np.de', 'konsum.de', 'selgros.de', 'tegut.com',
    'famila-nordost.de', 'cap-markt.de', 'edeka-foodservice.de',
    'thalia.de', 'westwing.de', 'chefkoch.de', 'obi.de',
    # Germany — banks
    'sparkasse.de', 'volksbank-vor-ort.de', 'vr.de',
    'deutsche-bank.de', 'commerzbank.de', 'postbank.de',
    'targobank.de', 'santander.de', 'hypovereinsbank.de', 'hvb.de',
    'ing.de', 'dkb.de', 'comdirect.de',
    # Germany — gas stations
    'tankstelle.aral.de', 'aral.de', 'shell.de', 'find.shell.com',
    'esso.de', 'total.de', 'jet-tankstellen.de', 'hem-tankstelle.de',
    'oil-tankstellen.de', 'hoyer-tankstellen.de', 'circlek-deutschland.de',

    # ════════════════════════════════════════════════════════════════════════
    # AUSTRIA
    # ════════════════════════════════════════════════════════════════════════
    'spar.at', 'hofer.at', 'billa.at', 'merkur.at', 'lidl.at',
    'interspar.at', 'eurospar.at',
    'raiffeisen.at', 'erste.at', 'sparkasse.at', 'volksbank.at',

    # ════════════════════════════════════════════════════════════════════════
    # SWITZERLAND
    # ════════════════════════════════════════════════════════════════════════
    'migros.ch', 'coop.ch', 'denner.ch', 'aldi.ch', 'lidl.ch',
    'spar.ch', 'volg.ch',
    'ubs.com', 'credit-suisse.com', 'postfinance.ch',
    'raiffeisen.ch', 'zkb.ch',

    # ════════════════════════════════════════════════════════════════════════
    # UK / IRELAND
    # ════════════════════════════════════════════════════════════════════════
    'tesco.com', 'sainsburys.com', 'asda.com', 'morrisons.com',
    'waitrose.com', 'aldi.co.uk', 'lidl.co.uk', 'iceland.co.uk',
    'boots.com', 'marksandspencer.com', 'johnlewis.com', 'next.co.uk',
    'argos.co.uk', 'currys.co.uk', 'screwfix.com', 'halfords.com',
    'greggs.co.uk', 'poundland.co.uk', 'bq.com',
    'hsbc.co.uk', 'barclays.co.uk', 'lloydsbank.com', 'natwest.com',
    'santander.co.uk', 'nationwide.co.uk',

    # ════════════════════════════════════════════════════════════════════════
    # FRANCE
    # ════════════════════════════════════════════════════════════════════════
    'carrefour.fr', 'e-leclerc.com', 'auchan.fr', 'intermarche.fr',
    'monoprix.fr', 'lidl.fr', 'aldi.fr', 'franprix.fr',
    'castorama.fr', 'leroy-merlin.fr', 'bricoman.fr',
    'bnpparibas.fr', 'societegenerale.fr', 'lcl.fr',
    'caisse-epargne.fr', 'creditagricole.fr', 'cic.fr',

    # ════════════════════════════════════════════════════════════════════════
    # SPAIN
    # ════════════════════════════════════════════════════════════════════════
    'mercadona.es', 'elcorteingles.es', 'dia.es', 'carrefour.es',
    'lidl.es', 'aldi.es', 'alcampo.es',
    'bbva.com', 'santander.es', 'caixabank.es', 'bankinter.es',

    # ════════════════════════════════════════════════════════════════════════
    # ITALY
    # ════════════════════════════════════════════════════════════════════════
    'esselunga.it', 'conad.it', 'coop.it', 'carrefour.it',
    'lidl.it', 'aldi.it', 'eurospin.it', 'pam.it',
    'unicredit.it', 'intesasanpaolo.com', 'bancamediolanum.it',

    # ════════════════════════════════════════════════════════════════════════
    # NETHERLANDS / BELGIUM
    # ════════════════════════════════════════════════════════════════════════
    'ah.nl', 'albert-heijn.nl', 'jumbo.com', 'lidl.nl', 'aldi.nl',
    'plus.nl', 'dirk.nl', 'dekamarkt.nl', 'vomar.nl',
    'colruyt.be', 'delhaize.be', 'carrefour.be', 'lidl.be', 'aldi.be',
    'ing.nl', 'rabobank.nl', 'abnamro.nl', 'asnbank.nl',
    'ing.be', 'kbc.be', 'belfius.be',

    # ════════════════════════════════════════════════════════════════════════
    # SWEDEN / NORWAY / DENMARK / FINLAND
    # ════════════════════════════════════════════════════════════════════════
    'ica.se', 'coop.se', 'willys.se', 'hemkop.se', 'lidl.se', 'netto.se',
    'swedbank.se', 'handelsbanken.se', 'nordea.se', 'seb.se',
    'rema1000.no', 'kiwi.no', 'coop.no', 'bunnpris.no', 'meny.no',
    'dnb.no', 'sparebank1.no',
    'netto.dk', 'bilka.dk', 'fotex.dk', 'aldi.dk', 'lidl.dk',
    'danskesupermarked.dk', 'rema1000.dk',
    'danskebank.dk', 'nordea.dk',
    's-kanava.fi', 'k-ruoka.fi', 'lidl.fi', 'prisma.fi',
    'nordea.fi', 'op.fi',

    # ════════════════════════════════════════════════════════════════════════
    # POLAND / CZECH / SLOVAKIA / HUNGARY
    # ════════════════════════════════════════════════════════════════════════
    'biedronka.pl', 'lidl.pl', 'aldi.pl', 'kaufland.pl', 'tesco.pl',
    'pko.pl', 'pkobp.pl', 'ing.pl', 'santander.pl', 'mbank.pl',
    'albert.cz', 'lidl.cz', 'kaufland.cz', 'tesco.cz', 'penny.cz',
    'lidl.sk', 'kaufland.sk', 'tesco.sk',
    'tesco.hu', 'aldi.hu', 'lidl.hu', 'spar.hu',

    # ════════════════════════════════════════════════════════════════════════
    # BALKANS — retail & bank chains
    # Important: German call-center / BPO offshore region
    # Serbian, Croatian, Slovenian companies often have German-speaking staff
    # ════════════════════════════════════════════════════════════════════════
    # Serbia (RS)
    'lidl.rs', 'maxi.rs', 'idea.rs', 'roda.rs', 'tempo.rs',
    'kaufland.rs', 'dis.rs',
    'banka-intesa.rs', 'raiffeisenbank.rs', 'unicredit.rs',
    # Croatia (HR)
    'konzum.hr', 'spar.hr', 'lidl.hr', 'kaufland.hr', 'tommy.hr',
    'ntl.hr', 'studenac.hr',
    'pbz.hr', 'zaba.hr', 'erste.hr', 'otp.hr',
    # Bosnia (BA)
    'bingo.ba', 'konzum.ba', 'mercator.ba', 'tropic.ba',
    'raiffeisen.ba', 'unicredit.ba',
    # Slovenia (SI)
    'mercator.si', 'spar.si', 'lidl.si', 'hofer.si', 'tus.si',
    'nkbm.si', 'nlb.si', 'raiffeisen.si', 'sparkasse.si',
    # North Macedonia (MK)
    'tinex.mk', 'ramstore.com.mk', 'lidl.mk', 'kaufland.mk',
    # Montenegro (ME)
    'konzum.me', 'mercator.me', 'idea-cg.me',
    # Albania (AL)
    'spar.al', 'conad.al', 'bigmarket.al',
    # Bulgaria (BG)
    'kaufland.bg', 'lidl.bg', 'billa.bg', 'fantastico.bg',
    'metro.bg', 'kaufland.bg',
    'dsk.bg', 'fibank.bg', 'unicreditbulbank.bg',

    # ════════════════════════════════════════════════════════════════════════
    # TURKEY — retail & bank chains (biggest German nearshore BPO country)
    # ════════════════════════════════════════════════════════════════════════
    'sok.com.tr', 'migros.com.tr', 'carrefoursa.com', 'bim.com.tr',
    'a101.com.tr', 'teknosa.com', 'mediamarkt.com.tr',
    'garantibbva.com.tr', 'isbank.com.tr', 'akbank.com',
    'yapikredi.com.tr', 'halkbank.com.tr', 'ziraatbank.com.tr',

    # ════════════════════════════════════════════════════════════════════════
    # MOROCCO — retail chains (German BPO offshore, Casablanca hub)
    # ════════════════════════════════════════════════════════════════════════
    'marjane.ma', 'carrefour.ma', 'aswak-assalam.ma', 'bim.ma',
    'label-vie.ma', 'attijari.ma', 'bmce.ma', 'cih.ma',

    # ════════════════════════════════════════════════════════════════════════
    # TUNISIA — retail chains (German BPO offshore)
    # ════════════════════════════════════════════════════════════════════════
    'carrefour.tn', 'monoprix.tn', 'giant.tn', 'geant.tn',
    'stb.com.tn', 'biat.com.tn', 'attijari.com.tn',

    # ════════════════════════════════════════════════════════════════════════
    # EGYPT — retail chains
    # ════════════════════════════════════════════════════════════════════════
    'carrefour.com.eg', 'spinneys-egypt.com', 'lulu.com.eg',
    'nbk.com.eg', 'cib.com.eg', 'qnb.com.eg',

    # ════════════════════════════════════════════════════════════════════════
    # RUSSIA / CIS
    # ════════════════════════════════════════════════════════════════════════
    'magnit.ru', 'pyaterochka.ru', 'perekrestok.ru', 'lenta.com',
    'auchan.ru', 'metro.ru', 'sberbank.ru', 'vtb.ru', 'alfabank.ru',

    # ════════════════════════════════════════════════════════════════════════
    # AUSTRALIA / NEW ZEALAND
    # ════════════════════════════════════════════════════════════════════════
    'woolworths.com.au', 'coles.com.au', 'aldi.com.au', 'iga.com.au',
    'jbhifi.com.au', 'harvey-norman.com.au', 'bigw.com.au',
    'bunnings.com.au', 'kmart.com.au', 'target.com.au',
    'commbank.com.au', 'anz.com.au', 'nab.com.au', 'westpac.com.au',
    'countdown.co.nz', 'newworld.co.nz', 'paknsave.co.nz',

    # ════════════════════════════════════════════════════════════════════════
    # CANADA
    # ════════════════════════════════════════════════════════════════════════
    'loblaws.ca', 'realcanadiansuperstore.ca', 'shoppers.ca',
    'shoppersdrugmart.ca', 'metro.ca', 'sobeys.com', 'safeway.ca',
    'costco.ca', 'dollarama.com', 'canadian-tire.ca',
    'timhortons.com',
    'rbc.com', 'scotiabank.com', 'bmo.com', 'cibc.com', 'td.com',

    # ════════════════════════════════════════════════════════════════════════
    # USA — retail / pharmacy / fast food
    # ════════════════════════════════════════════════════════════════════════
    'walmart.com', 'target.com', 'samsclub.com', 'stores.bestbuy.com',
    'homedepot.com', 'lowes.com', 'kohls.com', 'tjmaxx.com',
    'marshalls.com', 'burlington.com', 'stores.burlington.com',
    'ulta.com', 'gamestop.com', 'stores.petco.com', 'petsmart.com',
    'autozone.com', 'stores.advanceautoparts.com', 'napaonline.com',
    'store.vioc.com', 'stores.staples.com',
    'officedepot.com', 'stores.michaels.com', 'stores.joann.com',
    'stores.hobbylobby.com', 'harborfreight.com', 'mattressfirm.com',
    'stores.ashleyfurniture.com', 'ikea.com',
    'locations.pizzahut.com', 'dominos.com', 'papajohns.com',
    'locations.fivebelow.com', 'stores.dickssportinggoods.com',
    'stores.dsw.com', 'footlocker.com', 'stores.partycity.com',
    'dollargeneral.com', 'familydollar.com', 'dollartree.com',
    'cvs.com', 'walgreens.com', '7-eleven.com', 'circlek.com',
    'speedway.com', 'stores.aldi.us',
    'stores.stopandshop.com', 'local.safeway.com',
    'stores.giantfoodstores.com', 'stores.hannaford.com',
    'local.shaws.com', 'local.acmemarkets.com', 'shoprite.com',
    'wegmans.com', 'publix.com', 'kroger.com', 'heb.com',
    'meijer.com', 'locations.traderjoes.com', 'wholefoodsmarket.com',
    'starbucks.com', 'mcdonalds.com', 'burgerking.com',
    'subway.com', 'kfc.com', 'chipotle.com', 'panera.com',
    # USA — banks
    'locators.bankofamerica.com', 'locator.chase.com',
    'wellsfargo.com', 'truist.com', 'locations.td.com',
    'locations.mtb.com', 'pnc.com', 'usbank.com', 'capitalone.com',
    'regions.com', 'citizensbank.com', 'ally.com',
    'discover.com', 'americanexpress.com',

    # ════════════════════════════════════════════════════════════════════════
    # GLOBAL hotel chains
    # ════════════════════════════════════════════════════════════════════════
    'marriott.com', 'hilton.com', 'ihg.com', 'hyatt.com',
    'wyndhamhotels.com', 'choicehotels.com', 'bestwestern.com',
    'radissonhotels.com', 'accor.com', 'all.accor.com',
    'hotel-bb.com', 'novotel.com', 'ibis.com', 'sofitel.com',
    'melia.com', 'nh-hotels.com', 'kempinski.com', 'mandarinorintal.com',

    # ════════════════════════════════════════════════════════════════════════
    # JAPAN — chains
    # ════════════════════════════════════════════════════════════════════════
    'seveneleven.co.jp', 'familymart.co.jp', 'lawson.co.jp',
    'yamada-denki.co.jp', 'yodobashi.com', 'bic-camera.com',
    'aeon.com', 'ito-yokado.com',
    'mufg.jp', 'smfg.co.jp', 'mizuho-fg.co.jp',

    # ════════════════════════════════════════════════════════════════════════
    # SOUTH KOREA — chains
    # ════════════════════════════════════════════════════════════════════════
    'emart.com', 'lotteshopping.com', 'gs25.gsretail.com',
    'hanabank.com', 'kbbank.com', 'shinhan.com',

    # ════════════════════════════════════════════════════════════════════════
    # CHINA / HK — chains
    # ════════════════════════════════════════════════════════════════════════
    'jd.com', 'tmall.com', 'taobao.com', 'pinduoduo.com',
    'icbc.com.cn', 'ccb.com', 'boc.cn', 'abchina.com',

    # ════════════════════════════════════════════════════════════════════════
    # INDIA — chains
    # ════════════════════════════════════════════════════════════════════════
    'flipkart.com', 'myntra.com', 'snapdeal.com',
    'reliancefresh.com', 'bigbazaar.com', 'dmart.in',
    'sbi.co.in', 'hdfcbank.com', 'icicibank.com', 'axisbank.com',

    # ════════════════════════════════════════════════════════════════════════
    # BRAZIL — chains
    # ════════════════════════════════════════════════════════════════════════
    'extra.com.br', 'carrefour.com.br', 'atacadao.com.br',
    'casasbahia.com.br', 'magazineluiza.com.br', 'americanas.com.br',
    'bb.com.br', 'bradesco.com.br', 'itau.com.br', 'caixa.gov.br',
    'santander.com.br', 'nubank.com.br',

    # ════════════════════════════════════════════════════════════════════════
    # MEXICO — chains
    # ════════════════════════════════════════════════════════════════════════
    'oxxo.com', 'walmartmexico.com.mx', 'soriana.com', 'chedraui.com.mx',
    'banamex.com', 'bbva.mx', 'banorte.com',

    # ════════════════════════════════════════════════════════════════════════
    # UAE — chains
    # ════════════════════════════════════════════════════════════════════════
    'luluhypermarket.com', 'carrefouruae.com', 'unioncoopuae.com',
    'emiratesnbd.com', 'mashreqbank.com', 'adcb.com', 'enbd.com',

    # ════════════════════════════════════════════════════════════════════════
    # SOUTH AFRICA
    # ════════════════════════════════════════════════════════════════════════
    'shoprite.co.za', 'checkers.co.za', 'woolworths.co.za',
    'clicks.co.za', 'dischem.co.za', 'pnp.co.za',
    'standardbank.co.za', 'fnb.co.za', 'absa.co.za', 'nedbank.co.za',
}

# URL path prefixes that indicate the URL is an aggregator listing page,
# not a company's own website.
# Checked only when the base domain is NOT already in JUNK_BASE_DOMAINS.
JUNK_PATH_PATTERNS: tuple[str, ...] = (
    '/maps/place/',       # google.com/maps/place/...
    '/pages/',            # facebook.com/pages/...
    '/business/',         # google.com/maps/business/...
    '/listing/',          # various aggregators
    '/places/',           # various aggregators
    '/biz/',              # yelp.com/biz/...
    '/location/',         # chain store locators
    '/locations/',        # chain store locators
    '/store/',            # chain store locators
    '/stores/',           # chain store locators
    '/filialen/',         # German chain filialen
    '/filiale/',          # German chain filiale
    '/branch/',           # Bank/retail branches
    '/branches/',         # Bank/retail branches
    '/standort/',         # German: "location"
    '/standorte/',        # German: "locations"
)

# Do NOT include wix.com, jimdo.com, squarespace.com, onepage.me —
# they may host real small-business websites.


def _extract_domain_and_path(website: str) -> tuple[str | None, str]:
    """Parse website and return (bare domain, path).

    Returns:
        Tuple of (domain without www/port, URL path lowercase).
    """
    try:
        url = website if '://' in website else 'https://' + website
        parsed = urlparse(url)
        netloc = parsed.netloc.lower().split(':')[0]
        if netloc.startswith('www.'):
            netloc = netloc[4:]
        return netloc or None, parsed.path.lower()
    except Exception:
        return None, ''


def _base_domain(domain: str) -> str:
    """Return the registrable base name without TLD.

    Examples:
        'tripadvisor.de' → 'tripadvisor'
        'maps.google.com' → 'google'
    """
    parts = domain.split('.')
    return parts[-2] if len(parts) >= 2 else parts[0]


class JunkWebsiteValidator(BaseValidator):
    """Excludes companies whose website belongs to a known aggregator, directory, or chain."""

    def validate(self, company: dict) -> ValidationResult:
        """Reject the company if its website domain is a known aggregator or chain.

        Matching strategy (in order):
        1. Exact match against JUNK_EXACT_DOMAINS (subdomain-specific entries).
        2. Exact match against JUNK_CHAIN_EXACT (big retail/bank/hotel chains).
        3. Base-domain match against JUNK_BASE_DOMAINS (catches all TLD variants).
        4. Path-pattern match — flags aggregator listing URLs on non-base-blocked domains.

        Args:
            company: Company dict; 'website' key is examined.

        Returns:
            ValidationResult with exclude=True when a junk domain is detected.
        """
        website = (company.get('website') or '').strip()
        if not website:
            return ValidationResult(valid=True)

        domain, path = _extract_domain_and_path(website)
        if not domain:
            return ValidationResult(valid=True)

        # 1. Exact subdomain match (e.g. maps.google.com)
        if domain in JUNK_EXACT_DOMAINS:
            return ValidationResult(
                valid=False, exclude=True,
                reason=f"Junk website: {domain}",
                metadata={'junk_domain': domain, 'junk_type': 'exact'},
            )

        # 2. Exact chain domain match (e.g. walmart.com, sparkasse.de)
        if domain in JUNK_CHAIN_EXACT:
            return ValidationResult(
                valid=False, exclude=True,
                reason=f"Junk website (chain): {domain}",
                metadata={'junk_domain': domain, 'junk_type': 'chain'},
            )

        # 3. Base-domain match (tripadvisor.de → tripadvisor → blocked)
        base = _base_domain(domain)
        if base in JUNK_BASE_DOMAINS:
            return ValidationResult(
                valid=False, exclude=True,
                reason=f"Junk website: {domain}",
                metadata={'junk_domain': domain, 'junk_type': 'base'},
            )

        # 4. Path-pattern match — URL is a listing page on an aggregator
        if path and any(path.startswith(pat) or pat in path for pat in JUNK_PATH_PATTERNS):
            return ValidationResult(
                valid=False, exclude=True,
                reason=f"Junk website (chain listing): {domain}{path[:60]}",
                metadata={'junk_domain': domain, 'junk_type': 'chain_path'},
            )

        return ValidationResult(valid=True)
