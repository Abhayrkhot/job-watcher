#!/usr/bin/env python3
"""Poll public job feeds and email newly discovered matching roles."""

from __future__ import annotations

import gzip
import hashlib
import html
import http.client
import json
import os
import re
import smtplib
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.message import EmailMessage
from datetime import datetime, timedelta, timezone
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = BASE_DIR / "state"
DB_PATH = STATE_DIR / "jobs.sqlite3"
BOARDS_PATH = STATE_DIR / "ats_boards.json"
FEEDS_PATH = STATE_DIR / "feeds.json"
BOOTSTRAP_BOARDS_PATH = BASE_DIR / "bootstrap" / "ats_boards.json"
BOOTSTRAP_FEEDS_PATH = BASE_DIR / "bootstrap" / "feeds.json"
ATS_BATCH_SIZE = 2000
HOT_POLL_SECONDS = 2 * 60
BASE_POLL_SECONDS = 10 * 60
# Workday hosts throttle (1500+ tenants share a few hosts), so quiet tenants wait longer.
# iCIMS has no cheap list (each poll reads a 100 KB search page), so like Workday its
# quiet boards are read every 20 minutes rather than 10.
# A YC company's jobs page is a 100 KB+ HTML page and small startups post rarely, so
# quiet YC boards are read hourly.
PROVIDER_BASE_POLL_SECONDS = {"workday": 20 * 60, "icims": 20 * 60, "yc": 60 * 60}
# Most boards a run reads from one site, oldest due first; the rest stay due. About 700
# YC boards read hourly is about 45 a run, so 60 leaves room without bursts to YC.
PROVIDER_RUN_CAPS = {"yc": 60}
# launchd starts a missed run the moment the Mac wakes, often before DNS is back.
NETWORK_WAIT_SECONDS = 60
NETWORK_RETRY_SECONDS = 5
NETWORK_CHECK_HOSTS = ("boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com")
# Companies often keep their slug when they switch ATS, so a board that starts
# returning 404 is probed under the same slug on the other public APIs.
MIGRATION_PROBE_URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json&limit=1",
    # Greenhouse customers moving to Gem's ATS keep their board name (Retool).
    "gem": "https://api.gem.com/job_board/v0/{slug}/job_posts/",
}
AGGREGATOR_INTERVAL_SECONDS = 15 * 60
AGGREGATOR_INTERVALS = {"jobicy": 6 * 60 * 60}
FEED_INTERVAL_SECONDS = 15 * 60
HEALTH_REPORT_INTERVAL_SECONDS = 24 * 60 * 60
HEARTBEAT_EXPECTED_SECONDS = 5 * 60
HEARTBEAT_GRACE_SECONDS = 10 * 60
MAX_JOB_AGE_SECONDS = 24 * 60 * 60
FUTURE_TIMESTAMP_GRACE_SECONDS = 5 * 60
# Postings that say they will not sponsor a work visa are dropped. Set
# JOB_WATCHER_KEEP_NO_SPONSORSHIP=1 to keep them.
FILTER_NO_SPONSORSHIP = os.environ.get("JOB_WATCHER_KEEP_NO_SPONSORSHIP") != "1"
SUPPORTED_PROVIDERS = {
    "ashby", "greenhouse", "lever", "lever-eu", "recruitee", "smartrecruiters",
    "workable", "workday", "oracle", "bamboohr", "rippling", "jobvite", "jazzhr",
    "amazon", "google", "apple", "meta", "eightfold", "icims", "ukg", "jibe", "gem", "yc",
}
# --- Role filter --------------------------------------------------------------
# Recall first: accept anything in the software / data / ML area and reject only
# clear disqualifiers (seniority, internships, 3+ years required, non-US,
# citizenship or clearance, excluded companies). Measured against a curated
# new-grad list with tools/eval_filter.py.

ROLE_NOUN_RE = re.compile(
    r"\b(?:engineers?|developers?|programmer|sde|swe|sdet|mts|technical staff|"
    r"(?:software|data|ml|machine learning|platform|security) engineering)\b"
)
# Analyst / associate / scientist titles span every field, so they need a
# software, data or ML word next to them.
WEAK_ROLE_NOUN_RE = re.compile(r"\b(?:scientists?|researchers?|analysts?|associates?)\b")
WEAK_ROLE_DOMAIN_RE = re.compile(
    r"\b(?:software|data|analytics|bi|business intelligence|machine learning|ml|ai|"
    r"artificial intelligence|deep learning|nlp|computer vision|quantitative|quant|"
    r"computational|applied|decision|full[- ]?stack|technology|product|"
    r"insights|statistic\w*)\b"
)
SELF_SUFFICIENT_ROLE_RE = re.compile(
    r"\b(?:developers?|programmer|sde|swe|sdet|mts|member of (?:the )?technical staff|"
    r"founding engineers?)\b"  # small labs and startups title their first engineers this way
)
DOMAIN_RE = re.compile(
    r"\b(?:software|sw|full[- ]?stack|back[- ]?end|front[- ]?end|web|mobile|ios|android|"
    r"apps?|application|applications|platforms?|infrastructure|infra|cloud|devops|"
    r"dev ops|sre|site reliability|production|systems software|embedded|firmware|"
    r"kernel|operating systems?|compilers?|gpu|cuda|hpc|performance|inference|"
    r"distributed|data|databases?|storage|analytics|bi|business intelligence|"
    r"machine learning|ml|mlops|ai|artificial intelligence|deep learning|llms?|"
    r"genai|generative|nlp|natural language|computer vision|vision|perception|"
    r"autonomy|autonomous|robotics|simulation|graphics|games?|gameplay|security|"
    r"cyber|cybersecurity|appsec|privacy|automation|qa|quality assurance|"
    r"solutions|forward[- ]deployed|deployed|deployment|integrations?|"
    r"implementation|tools|tooling|developer productivity|developer experience|"
    r"products?|growth|payments|blockchain|crypto|smart contracts?|quantitative|"
    r"quant|algorithms?|research|applied|decision|computational|"
    r"scientific computing|python|java|c\+\+|golang|rust|javascript|typescript|"
    r"react|node|salesforce|servicenow|search|ranking|recommendations?|"
    r"networking|network software|observability|reliability|generalist|"
    r"technology)\b"
)
HARDWARE_RE = re.compile(
    r"\b(?:lithography|semiconductor|wafer|metrology|defectivity|controls?|change control|"
    r"product development|r&d|wireless|lab|laboratory|mechanical|civil|structural|electrical|electronics?|hardware|"
    r"manufacturing|process|chemical|rf|analog|mixed[- ]signal|asic|fpga|soc|"
    r"silicon|vlsi|layout|pcb|packaging|materials|industrial|environmental|"
    r"facilities|facility|physical|construction|field|propulsion|avionics|thermal|optical|optics|"
    r"photonics|mechatronics|power|battery|hvac|geotechnical|transportation|"
    r"traffic|water|mining|petroleum|nuclear|biomedical|clinical|quality|test|"
    r"validation|verification|sales|service|maintenance|reliability)\b"
)
SOFTWARE_CORE_RE = re.compile(
    r"\b(?:software|sw|full[- ]?stack|back[- ]?end|front[- ]?end|web|mobile|cloud|"
    r"devops|sre|site reliability|data|machine learning|ml|ai|llms?|"
    r"firmware|embedded software|test automation|sdet|quality assurance|"
    r"developers?|programmer|python|java|c\+\+|bi)\b"
)
EXCLUDED_TITLE_RE = re.compile(
    r"\b(?:intern|interns|internship|internships|co-?op|senior|sr|staff|principal|"
    r"lead|leader|manager|director|head|vp|vice president|chief|cto|distinguished|"
    r"professor|lecturer|postdoc(?:toral)?|post-doc|technician|recruiter|"
    r"account executive|experienced|expert|mid[- ]?level|iii|iv|v|vi|3|4|5|contractor|"
    r"part[- ]time|fixed[- ]term|temporary|temp|annotat\w*|tutor|raters?|speakers?|"
    r"contract (?:student|worker|role|position)|extern|externship|flexible hours|"
    r"avp|svp|evp|assistant vice president|post doc|administrator|coordinator|assistant|"
    r"freelance|hourly|summer|mba|seasonal)\b|\(contract\)|- contract\b"
)
ANALYST_DIRECT_RE = re.compile(
    r"\b(?:data|analytics|bi|business intelligence|quantitative|quant|statistical|insights|"
    r"data science|machine learning|ml)\s+(?:\w+\s+)?analysts?\b"
)
ANALYST_TRAILING_RE = re.compile(
    r"\banalysts?\s*[,\-–:(/]\s*(?:[\w&\-]+\s+){0,4}?"
    r"(?:data|analytics|full[- ]?stack|software|machine learning)\b"
)
ASSOCIATE_DIRECT_RE = re.compile(r"\b(?:software|data|engineering|analytics|technology)\s+associates?\b")
BUSINESS_RE = re.compile(
    r"\b(?:facility|facilities|finance|financial|vendor|procurement|strategy|strategic|"
    r"business|marketing|operations|sales|compliance|risk|audit|accounting|tax|hr|"
    r"human resources|real estate|supply chain|legal|privacy)\b"
)
SCIENCE_DOMAIN_RE = re.compile(
    r"\b(?:data|machine learning|ml|ai|artificial intelligence|deep learning|nlp|"
    r"computer vision|vision|robotics|computational|applied|decision|research|quantitative)\b"
)
NON_TECH_SCIENCE_RE = re.compile(
    r"\b(?:bio\w*|chem\w*|pharma\w*|drug|clinical|lab|laboratory|lcms|assay|humanities|"
    r"arts|ethics|social|psych\w*|materials?|protein|genomic\w*|cell|immun\w*|pathology|"
    r"toxicology|formulation|analytical|bioanalytical|physics|environmental|agricultur\w*|food)\b"
)
ML_STRONG_RE = re.compile(
    r"\b(?:machine learning|ml|ai|artificial intelligence|deep learning|computational|nlp|"
    r"computer vision)\b"
)
TECHNICAL_STAFF_RE = re.compile(r"\b(?:member of (?:the )?)?technical staff\b")
NEW_GRAD_TITLE_RE = re.compile(
    r"new grad|new college grad|university grad|graduate|early career|"
    r"entry[- ]level|campus|class of 20\d\d|junior|\bassociate\b|early talent"
)
# Your standing exclusions: prop/quant trading, ByteDance/TikTok, aerospace and
# defense. Extend or trim in state/excluded_companies.json (a JSON list of names).
DEFAULT_EXCLUDED_COMPANIES = (
    # proprietary and quant trading
    "Hudson River Trading", "HRT", "Five Rings", "Susquehanna",
    "Susquehanna International Group", "SIG", "Optiver", "Belvedere Trading",
    "Jane Street", "Citadel", "Citadel Securities", "DRW", "Jump Trading",
    "Wolverine Trading", "IMC", "IMC Trading", "Headlands Technologies", "Akuna Capital",
    "Old Mission", "Virtu", "Virtu Financial", "Flow Traders", "Tower Research Capital",
    "XTX Markets", "Radix Trading", "Chicago Trading Company", "PEAK6", "Maven Securities",
    "Da Vinci", "Tradebot", "Two Sigma", "D. E. Shaw", "DE Shaw", "Renaissance Technologies",
    "Hudsonrivertrading", "Fiverings", "Janestreet", "Jumptrading", "Belvederetrading",
    # ByteDance / TikTok
    "ByteDance", "TikTok",
    # aerospace and defense
    "SpaceX", "Anduril", "Anduril Industries", "Andurilindustries", "Shield AI", "Shieldai",
    "Saronic", "Lockheed Martin", "Northrop Grumman", "Raytheon", "RTX", "Boeing",
    "General Dynamics", "L3Harris", "BAE Systems", "Leidos", "Peraton",
    "Booz Allen Hamilton", "CACI", "SAIC", "ManTech", "Huntington Ingalls", "Textron",
    "Rocket Lab", "Rocketlab", "Relativity Space", "Relativity", "Blue Origin",
    "United Launch Alliance", "ULA", "Sierra Space", "Firefly Aerospace", "Astranis",
    "Palantir", "Palantir Technologies", "Accenture Federal Services",
    "Accenturefederalservices", "CGS Federal", "Cgsfederal", "Voyager Technologies",
    "Voyagertechnologiesinc", "Epirus", "Castelion", "Hadrian", "Skydio", "Hermeus",
    "Joby Aviation", "Archer Aviation", "Boom Supersonic", "Varda Space", "K2 Space",
    "Apex Space", "Vast", "Shield", "f7d8749a-72d6-407c-bf98-292ea630c73a",
    "Fantom Corporation", "Graham Capital Management", "Grahamcapitalmanagement", "Amentum",
    # intelligence and defense contractors whose roles need a clearance
    "Wyetech", "Agile Defense", "Agiledefense", "BTI360", "Bti36021", "GRVTY",
    "Freedom Consulting Group", "Freedomconsulting", "Anavation", "Anavationllc",
    "Honeywell Aerospace",
)
EXCLUDED_COMPANIES_PATH = STATE_DIR / "excluded_companies.json"
US_STATE_CODES = (
    "AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|"
    "MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|"
    "VT|VA|WA|WV|WI|WY|DC"
)
US_STATE_CODE_SET = set(US_STATE_CODES.split("|"))
# Case-sensitive on purpose: "Remote in Canada" must not read as Indiana.
US_STATE_CODE_RE = re.compile(rf",\s*(?:{US_STATE_CODES})\b")
US_LOCATION_RE = re.compile(
    r"\b(?:united states|usa|u\.s\.a?\.?|us|america|"
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|"
    r"florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|"
    r"maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|"
    r"nebraska|nevada|new hampshire|new jersey|new mexico|new york|north carolina|"
    r"north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|"
    r"south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|"
    r"wisconsin|wyoming|"
    r"nyc|sf|bay area|silicon valley|san francisco|seattle|boston|austin|chicago|"
    r"los angeles|san diego|san jose|palo alto|mountain view|menlo park|sunnyvale|"
    r"santa clara|redwood city|oakland|berkeley|redmond|bellevue|kirkland|denver|"
    r"boulder|atlanta|miami|dallas|houston|pittsburgh|philadelphia|baltimore|"
    r"raleigh|durham|nashville|salt lake city|phoenix|portland|minneapolis|detroit|"
    r"ann arbor|madison|columbus|cambridge, ma|somerville|arlington, va|"
    r"jersey city|hoboken|brooklyn|manhattan|irvine|santa monica|culver city)\b",
    re.I,
)
NON_US_LOCATION_RE = re.compile(
    r"\b(?:canada|toronto|vancouver|montreal|ontario|quebec|united kingdom|uk|"
    r"england|london|ireland|dublin|germany|berlin|munich|france|paris|spain|"
    r"madrid|barcelona|portugal|lisbon|netherlands|amsterdam|poland|warsaw|"
    r"switzerland|zurich|sweden|stockholm|denmark|norway|finland|israel|tel aviv|"
    r"india|bangalore|bengaluru|hyderabad|pune|chennai|delhi|mumbai|singapore|"
    r"japan|tokyo|korea|seoul|china|beijing|shanghai|shenzhen|hong kong|taiwan|"
    r"taipei|australia|sydney|melbourne|new zealand|brazil|sao paulo|mexico|"
    r"argentina|colombia|chile|emea|apac|latam|europe|eu|philippines|vietnam|"
    r"indonesia|malaysia|thailand|pakistan|nigeria|kenya|egypt|south africa|uae|"
    r"dubai|saudi|qatar|turkey|istanbul|romania|bucharest|ukraine|czech|prague|"
    r"hungary|budapest|greece|italy|milan|rome|belgium|brussels|austria|vienna|"
    r"estonia|serbia|belgrade|costa rica|peru|"
    r"noida|gurgaon|gurugram|kolkata|ahmedabad|kochi|cochin|coimbatore|trivandrum|"
    r"thiruvananthapuram|mysore|mysuru|indore|jaipur|chandigarh|vadodara|nagpur|"
    r"visakhapatnam|bhubaneswar|karnataka|maharashtra|telangana|tamil nadu|uttar pradesh|"
    r"haryana|kerala|gujarat|west bengal|andhra pradesh|bangladesh|dhaka|sri lanka|colombo|"
    r"nepal|kathmandu|karachi|lahore|islamabad|manila|cebu|lagos|nairobi|cairo|krakow|"
    r"wroclaw|cluj|sofia|bulgaria|lithuania|vilnius|latvia|riga|croatia|zagreb|slovakia|"
    r"bratislava|slovenia|guadalajara|monterrey|bogota|medellin|buenos aires|santiago|"
    r"montevideo|uruguay|kuala lumpur|jakarta|ho chi minh|hanoi|bangkok|"
    r"ind|gbr|deu|fra|esp|pol|mex|bra|chn|jpn|kor|sgp|aus|irl|nld|isr|phl|vnm|rou|hun|"
    r"cze|che|swe|nor|dnk|fin|bel|aut|ita|prt|tur|egy|zaf|nga|ken|pak|bgd|lka|mys|tha|"
    r"idn|arg|chl|cri)\b",
    re.I,
)
GENERIC_LOCATION_RE = re.compile(
    r"^(?:remote|anywhere|hybrid|flexible|distributed|virtual|work from home|wfh|"
    r"multiple locations|various locations|\d+ locations|remote[- ]first|tbd|)$",
    re.I,
)
ENTRY_DESCRIPTION_RE = re.compile(
    r"\b(?:new|recent) (?:college |university )?grad(?:uate)?s?\b|\bearly career\b|"
    r"\bentry[ -]level\b|\b0\s*(?:-|to)\s*[123] years?\b|"
    r"\b1\s*(?:-|to)\s*[23] years?\b|\b(?:up to|less than) [23] years?\b|"
    r"\bno (?:prior |professional )?experience (?:is )?(?:required|necessary)\b|"
    r"\bclass of 20\d\d\b|\bgraduating (?:in|by) 20\d\d\b",
    re.I,
)
_US = r"(?:u\.?\s?s\.?|united states)"
CITIZENSHIP_REQUIREMENT_RE = re.compile(
    rf"\b(?:must|required to|need to|needs to)\s+(?:be|hold|have|possess)\s+"
    rf"(?:a\s+|an\s+)?(?:{_US}\s+)?citizen(?:s|ship)?\b"
    rf"|\b{_US}\s+citizenship\s+(?:is\s+)?(?:required|a requirement|mandatory)\b"
    rf"|\brequires?\s+{_US}\s+citizenship\b"
    rf"|\b{_US}\s+citizens?\s+only\b|\bonly\s+(?:{_US}\s+)?citizens\b"
    rf"|\bcitizenship\s+(?:is\s+)?required\b"
    rf"|\b{_US}\s+citizen(?:ship|s)?\s+or\s+(?:lawful\s+)?permanent\s+residen"
    rf"|\b(?:active|current)\s+(?:(?:top\s+)?secret|ts/sci|security|government)\s+clearance\b"
    rf"|\b(?:ability|able)\s+to\s+(?:obtain|acquire|get)\s+(?:and\s+maintain\s+)?"
    rf"(?:a\s+|an\s+)?(?:{_US}\s+)?(?:government\s+)?(?:security\s+)?clearance\b"
    rf"|\bmust\s+be\s+(?:a\s+)?{_US}\s+persons?\b|\b{_US}\s+person\s+(?:status\s+)?(?:is\s+)?required\b"
    # Clearances and the programs that imply them ("TS/SCI with Full Scope Polygraph",
    # "Active DoD Secret", "TS Clearance", "Public Trust clearance").
    rf"|\bts\s*/\s*sci\b|\btop\s+secret\b|\bpolygraph\b|\b(?:full[- ]scope|ci)\s+poly\b|\+\s*poly\b"
    rf"|\bts\s+clearance\b"
    rf"|\b(?:active|current)\s+(?:(?:dod|doe|dhs|u\.?s\.?|government|federal)\s+){{1,2}}secret\b"
    rf"|\b(?:active|current)\s+secret\s+(?:clearance|level|or\s+higher)\b"
    rf"|\bpublic\s+trust\s+(?:clearance|position|investigation|suitability|background|level|eligib)"
    rf"|\b(?:obtain|maintain|hold|possess)\s+(?:and\s+maintain\s+)?(?:a\s+|an\s+)?(?:active\s+)?public\s+trust\b"
    rf"|\b(?:ability|able|eligible)\s+to\s+(?:obtain|acquire|get)\s+(?:and\s+maintain\s+)?"
    rf"(?:a\s+|an\s+|the\s+)?(?:required\s+)?(?:customer\s+|government\s+|federal\s+|dod\s+)?"
    rf"(?:security\s+)?clearance\b"
    # "United States Citizenship and position-appropriate security clearance are required"
    rf"|\b{_US}\s+citizenship\b[^.;?]{{0,80}}?\b(?:is|are)\s+required\b"
    # ITAR and export control: "only open to U.S. Citizens", "only to U.S. Persons"
    rf"|\b(?:only|exclusively)\s+(?:be\s+)?(?:open|available)\s+to\s+(?:{_US}\s+)?citizens\b"
    rf"|\b(?:only|must|required|limited)\b[^.;?]{{0,80}}?\b{_US}\s+persons?\b"
    rf"|\b{_US}\s+persons?\b[^.;?]{{0,40}}?\b(?:only|required)\b"
    rf"|\btemporary\s+visas?\b[^.;?]{{0,120}}?\b(?:not|in)eligible",
    re.I,
)
# Work authorization without sponsorship. A posting that says so rules out anyone
# on a student visa, OPT or an H-1B, so it is rejected like a citizenship rule.
_SPONSOR = r"(?:visa\s+|immigration\s+|employment\s+|work\s+|h-?1b\s+)?sponsor(?:ship|s|ing)?\b"
_SPONSOR_NEGATION = (
    r"(?:does not|do not|did not|will not|would not|cannot|can not|can't|won't|doesn't|"
    r"don't|is not|are not|isn't|unable to|not able to|no longer|not currently|"
    r"not in a position to)"
)
NO_SPONSORSHIP_RE = re.compile(
    # "does not offer support or sponsorship", "unable to provide visa sponsorship"
    rf"\b{_SPONSOR_NEGATION}\s+(?:(?!require|need)[\w/-]+\s+){{0,4}}?{_SPONSOR}"
    # "Visa sponsorship is not available", "sponsorship will not be provided"
    rf"|\b{_SPONSOR}\s*(?:is|are|will)?\s*(?:not|un)\s*(?:be\s+)?"
    rf"(?:available|offered|provided|possible|supported|considered)"
    # "No sponsorship offered" (but not "no sponsorship information" or "no sponsorship needed")
    rf"|\bno\s+{_SPONSOR}(?!\s+(?:is\s+)?(?:required|needed|necessary|information|info|details|"
    rf"mention|language|data)\b)"
    # "without the need for employer sponsorship", "without current or future sponsorship"
    rf"|\bwithout\s+(?:the\s+|a\s+)?(?:(?:need|requirement)\s+(?:for|of)\s+)?(?:[\w/-]+\s+){{0,4}}?{_SPONSOR}"
    rf"|\bnot\s+(?:be\s+)?eligible\s+for\s+(?:[\w/-]+\s+){{0,2}}?{_SPONSOR}"
    # "must not require sponsorship", "and not require Toyota support or sponsorship"
    rf"|\b(?:must|should|and|who do|will)\s+not\s+(?:now\s+or\s+in\s+the\s+future\s+)?"
    rf"(?:require|need)\b[^.;?]{{0,50}}?\bsponsor"
    # "unable to offer employment to ... those who require sponsorship"
    rf"|\b{_SPONSOR_NEGATION}\s+(?:\w+\s+){{0,3}}?(?:hire|employ|consider|offer employment)\b"
    rf"[^.;?]{{0,120}}?\b(?:require|need)s?\b[^.;?]{{0,40}}?\bsponsor"
    rf"|\b{_SPONSOR}\s*:\s*(?:no|none|not available|unavailable)\b"
    rf"|\bunable to (?:sponsor|transfer)\b",
    re.I,
)
SPONSORSHIP_OFFERED_RE = re.compile(
    rf"\b(?:we|company|employer)\s+(?:do|does|will|can|may|are able to|is able to)\s+(?:also\s+)?sponsor"
    rf"|\b{_SPONSOR}\s+(?:is\s+|may\s+be\s+)?(?:available|offered|provided|supported)\b"
    rf"|\b(?:offer|offers|provide|provides)\s+(?:\w+\s+){{0,2}}?{_SPONSOR}"
    rf"|\bsupport\s+h-?1b\b|\bh-?1b\s+transfers?\s+(?:are\s+)?(?:welcome|supported)",
    re.I,
)
NEGATED_BEFORE_RE = re.compile(r"(?:\b(?:not|no|unable|cannot|never|without)\b|n't)[^.;?]{0,30}$", re.I)
FORM_QUESTION_RE = re.compile(r"[^.!;\n]*\?")
_WORD_NUMBER_NAMES = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen"
).split()
WORD_NUMBERS = {name: value for value, name in enumerate(_WORD_NUMBER_NAMES)}
_NUMBER = rf"\d{{1,2}}|{'|'.join(_WORD_NUMBER_NAMES)}"
YEARS_RE = re.compile(
    rf"\b(?P<low>{_NUMBER})\s*"
    rf"(?:\+|plus)?\s*(?:(?:-|–|to)\s*(?P<high>{_NUMBER})\s*\+?\s*)?(?:years?|yrs?)\b",
    re.I,
)
# "three (3) years" and "3 (three) years" read as "3 years".
PAREN_NUMBER_RE = re.compile(
    rf"\b(?:(?:{'|'.join(_WORD_NUMBER_NAMES)})\s*\((\d{{1,2}})\+?\)|(\d{{1,2}})\s*\((?:{'|'.join(_WORD_NUMBER_NAMES)})\))",
    re.I,
)
# Cues read around each figure, not across the whole sentence, so "ideally at a
# startup" after "4+ years ..." does not make the years optional.
SOFT_BEFORE_RE = re.compile(
    r"(?:\b(?:preferred|nice[- ]to[- ]have|bonus(?: points)?|desired|desirable|a plus)\b[^.;]{0,30}"
    r"|\b(?:ideally|preferably|optionally)\b[^.;,]{0,15})$",
    re.I,
)
SOFT_AFTER_RE = re.compile(
    r"\b(?:preferred|preferable|(?:is|are|a|big)\s+plus|nice[- ]to[- ]have|desired|desirable|bonus)\b",
    re.I,
)
HARD_BEFORE_RE = re.compile(
    r"\b(?:minimum(?:\s+of)?|at\s+least|required|requires?|must\s+have|needs?)\s*:?\s*"
    r"(?:a\s+)?(?:minimum\s+of\s+)?$",
    re.I,
)
HARD_AFTER_RE = re.compile(r"^\s*(?:of\s+[^.;]{0,60}?)?\b(?:is\s+|are\s+)?(?:required|mandatory)\b", re.I)
# Figures that are not an experience requirement: "less than 3 years", "within the
# last five years", "after 3 years", "a 4 year university", "18 years of age".
NOT_A_REQUIREMENT_BEFORE_RE = re.compile(
    r"\b(?:less than|fewer than|under|up to|no more than|at most|maximum of|after|every|each|"
    r"(?:within|in|during|for)\s+(?:the\s+|your\s+)?(?:past|last|next|first|initial))\s*$",
    re.I,
)
NOT_A_REQUIREMENT_AFTER_RE = re.compile(
    r"^[\s-]*(?:old\b|of age\b|in a row\b|in business\b|(?:accredited\s+)?"
    r"(?:college|university|degree|bachelor|program|institution|school)\b)",
    re.I,
)
REQUIREMENT_CUE_RE = re.compile(
    r"experien|required|requires|requirement|minimum|at least|must have",
    re.I,
)
COMPANY_HISTORY_RE = re.compile(
    r"(?:over|more than|nearly|almost|for (?:the )?(?:past|last)|around for|in business for|"
    r"founded|since|history of)\s*$", re.I
)
_N = rf"({_NUMBER})"
# Tiered requirements ("BS + 6 years OR MS + 5 years OR PhD"): the Master's path applies.
MASTERS_YEARS_RE = re.compile(
    rf"\b(?:master'?s|ms|m\.s\.|msc)\b[^.;]{{0,60}}?\b{_N}\s*\+?\s*(?:years?|yrs)\b"
    rf"|\b{_N}\s*\+?\s*(?:years?|yrs)\b[^.;]{{0,40}}?\b(?:with|and|plus)\s+(?:an?\s+)?"
    rf"(?:master'?s|ms|m\.s\.)\b",
    re.I,
)
DEGREE_OR_YEARS_RE = re.compile(
    rf"\bdegree\b[^.;]{{0,80}}?\bor\s+(?:a\s+)?(?:minimum\s+of\s+|at\s+least\s+)?{_N}\s*\+?\s*(?:years?|yrs)"
    r"|\b(?:may|can)\s+be\s+substituted\b|\bin\s+lieu\s+of\s+(?:a\s+|the\s+)?(?:\w+\s+){0,2}?degree\b",
    re.I,
)
MASTERS_ALTERNATIVE_RE = re.compile(
    r"\b(?:or|with)\s+(?:an?\s+|the\s+)?(?:master'?s|ms|m\.s\.|mba|ph\.?d\.?|doctorate|"
    r"graduate degree|advanced degree)\b",
    re.I,
)
NEW_GRAD_CREDIT_RE = re.compile(
    r"\binternships?\b|\bco-?ops?\b|\bacademic\b|\bcoursework\b|\bresearch experience\b", re.I
)
SEPARATE_TRACK_RE = re.compile(r"\bexperienced hires?\b|\bfor senior\b", re.I)
# Leveled postings ("Level 1 - no experience required. Level 2 - Two years ...
# Level 3 - Four years ..."): the higher levels are a separate track.
HIGHER_LEVEL_RE = re.compile(
    r"^\W*(?:for\s+)?(?:level|tier|grade)\s+(?:[2-9]|ii|iii|iv|v|two|three|four|five)\b", re.I
)
PREFERRED_CUE_RE = re.compile(
    r"\b(?:preferred|nice[- ]to[- ]have|bonus|(?:is|are|a|big) plus|ideally|desired|"
    r"desirable|preferably)\b",
    re.I,
)
# Sentences where the years are an alternative a new grad can satisfy:
# "or a Master's", "with a PhD", "degree or 4 years", "internships count".
NEW_GRAD_SUBSTITUTE_RE = re.compile(
    r"\b(?:or|with)\s+(?:an?\s+|the\s+)?(?:master'?s|ms|m\.s\.|mba|ph\.?d\.?|doctorate|"
    r"graduate degree|advanced degree)\b"
    r"|\bdegree\b[^.;]{0,80}?\bor\s+(?:\d{1,2}|one|two|three|four|five|six)\s*\+?\s*(?:years?|yrs)"
    r"|\binternships?\b|\bco-?ops?\b|\bacademic\b|\bcoursework\b|\bresearch experience\b"
    r"|\bexperienced hires?\b|\bfor senior\b",
    re.I,
)
SENIOR_PHRASE_RE = re.compile(
    r"\bsenior[- ]level experience\b|\bseasoned (?:software )?engineer\b|"
    r"\bmid[- ]?(?:senior[- ])?level\b|\bmid[- ]senior\b|\b(?:several|many|multiple) years\b|"
    r"\bproven track record\b|"
    r"\b(?:deep|extensive|significant|substantial) (?:professional |industry |hands-on )?"
    r"(?:expertise|experience) (?:in|with|building|designing|developing|leading|shipping|"
    r"working|writing|running|operating|delivering)\b|"
    r"\b(?:an?|seeking|looking for)\s+(?:highly\s+)?experienced\s+"
    r"(?:software\s+|backend\s+|full[- ]stack\s+)?engineer\b(?!s)",
    re.I,
)
OPTIONAL_HEADER_RE = re.compile(
    r"\b(?:(?:preferred|desired|bonus|additional|nice[- ]to[- ]have)\s+(?:qualifications|skills|"
    r"requirements|experience|points)|nice[- ]to[- ]haves?|bonus points|considerations for top "
    r"candidates|it(?:'s| is| would be) a plus if|pluses)\b\s*:?",
    re.I,
)
REQUIRED_HEADER_RE = re.compile(
    r"\b(?:(?:basic|minimum|required|must[- ]have)\s+(?:qualifications|skills|requirements|"
    r"experience)|qualifications|requirements|what you(?:'ll| will) need(?: to succeed)?|"
    r"what we(?:'re| are) looking for|who you are|about you)\b\s*:?",
    re.I,
)
# One pass, optional headers first, so "Preferred Qualifications" is never read as
# a bare "Qualifications" header.
SECTION_HEADER_RE = re.compile(
    f"(?P<optional>{OPTIONAL_HEADER_RE.pattern})|(?P<required>{REQUIRED_HEADER_RE.pattern})", re.I
)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n+|\s+[•·▪]\s*|\s+-\s+(?=[A-Z])")


def normalize_title(title: object) -> str:
    text = html.unescape(str(title or "")).lower().replace(" ", " ")
    text = re.sub(r"[‐-―−]", "-", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_company(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def load_excluded_companies() -> set[str]:
    names = list(DEFAULT_EXCLUDED_COMPANIES)
    try:
        if EXCLUDED_COMPANIES_PATH.exists():
            names = json.loads(EXCLUDED_COMPANIES_PATH.read_text())
    except (OSError, ValueError) as exc:
        print(f"job-watcher: ignoring unreadable {EXCLUDED_COMPANIES_PATH}: {exc}", file=sys.stderr)
    return {normalize_company(name) for name in names if normalize_company(name)}


EXCLUDED_COMPANIES = load_excluded_companies()


def is_excluded_company(job: dict) -> bool:
    candidates = [job.get("company_name")]
    board_key = str(job.get("board_key") or "")
    if ":" in board_key:
        candidates.append(board_key.split(":", 1)[1])
    return any(normalize_company(value) in EXCLUDED_COMPANIES for value in candidates if value)


def in_role_family(title: object) -> bool:
    text = normalize_title(title)
    core_text = re.sub(r"\bdata ?cent(?:er|re)s?\b", " ", text)
    if HARDWARE_RE.search(text) and not SOFTWARE_CORE_RE.search(core_text):
        return False
    if ROLE_NOUN_RE.search(text):
        return bool(SELF_SUFFICIENT_ROLE_RE.search(text) or DOMAIN_RE.search(text))
    nouns = {match.group(0).rstrip("s") for match in WEAK_ROLE_NOUN_RE.finditer(text)}
    if not nouns:
        return False
    if "analyst" in nouns:
        # "Data Analyst", "Analytics Analyst", "Analyst, Data Systems" -- not
        # "Facility Analyst" or "Business Analyst, Finance AI".
        trailing = ANALYST_TRAILING_RE.search(text)
        if ANALYST_DIRECT_RE.search(text) or (trailing and not BUSINESS_RE.search(text)):
            return True
    if "associate" in nouns and ASSOCIATE_DIRECT_RE.search(text):
        return True
    if nouns & {"scientist", "researcher"} and SCIENCE_DOMAIN_RE.search(text):
        # Lab, pharma and humanities scientists need an ML or computational angle.
        return not (NON_TECH_SCIENCE_RE.search(text) and not ML_STRONG_RE.search(text))
    return False


def has_excluded_title(title: object) -> bool:
    text = TECHNICAL_STAFF_RE.sub(" ", normalize_title(title))
    return bool(EXCLUDED_TITLE_RE.search(text))


def title_rejection(title: object) -> str | None:
    if has_excluded_title(title):
        return "excluded_seniority_or_internship"
    if not in_role_family(title):
        return "outside_role_families"
    return None


# A "Remote" or blank location counts only if the posting itself says US.
US_REMOTE_EVIDENCE_RE = re.compile(
    r"\b(?:united states|u\.s\.|usa|us[- ]based|based in the us|(?:anywhere|located|reside|"
    r"residing) (?:in|within) the (?:us|u\.s\.|united states)|within the (?:us|u\.s\.)|"
    r"us time ?zones?|(?:eastern|pacific|central|mountain) time|est|pst|cst)\b",
    re.I,
)
EXPLICIT_US_RE = re.compile(r"\b(?:united states|usa|u\.s\.a?\.?)\b", re.I)


def location_is_us(value: str, allow_bare_code: bool = True) -> bool:
    if EXPLICIT_US_RE.search(value):
        return True
    if NON_US_LOCATION_RE.search(value):
        return False  # "Noida, Uttar Pradesh, India" is not Indiana
    if allow_bare_code and value.strip(" .") in US_STATE_CODE_SET:
        return True
    return bool(US_STATE_CODE_RE.search(value) or US_LOCATION_RE.search(value))


def is_us_location(locations: list[str], description: str | None = None) -> bool:
    values = [re.sub(r"\s+", " ", str(value)).strip() for value in locations or []]
    foreign = any(NON_US_LOCATION_RE.search(value) for value in values)
    if any(location_is_us(value, allow_bare_code=not foreign) for value in values):
        return True
    if foreign:
        return False
    # Only "Remote", "Hybrid" or nothing at all: keep it only if the posting says US.
    if not all(GENERIC_LOCATION_RE.match(value.strip(" ,;()-")) for value in values):
        return False
    return bool(description and US_REMOTE_EVIDENCE_RE.search(description))


def stated_matches(pattern: re.Pattern, text: str):
    """Matches that are statements, skipping application-form questions such as
    "Will you now or in the future require sponsorship?"."""
    for match in pattern.finditer(text):
        if not FORM_QUESTION_RE.match(text, match.end(), match.end() + 200):
            yield match


def description_mentions_citizenship_requirement(description: str) -> bool:
    """False when the posting requires citizenship, a US-person status or a clearance."""
    text = description or ""
    for match in stated_matches(CITIZENSHIP_REQUIREMENT_RE, text):
        # "which may include meeting the definition of a U.S. Person" is a maybe.
        if not re.search(r"\bmay\b", text[max(0, match.start() - 60): match.end()], re.I):
            return False
    return True


def refuses_sponsorship(description: str) -> bool:
    """True when the posting says it will not sponsor a work visa ("Visa sponsorship
    is not available", "must be authorized to work without sponsorship"), unless it
    also says it does sponsor ("We do sponsor visas!")."""
    text = description or ""
    if next(stated_matches(NO_SPONSORSHIP_RE, text), None) is None:
        return False
    offered = (
        match for match in SPONSORSHIP_OFFERED_RE.finditer(text)
        if not NEGATED_BEFORE_RE.search(text[max(0, match.start() - 40): match.start()])
    )
    return next(offered, None) is None


def potential_match(job: dict) -> bool:
    return rejection_reason(job) not in {
        "inactive", "missing_posted_time", "outside_24_hours", "excluded_company",
        "excluded_seniority_or_internship", "outside_role_families", "outside_us",
    }


def _number(raw: str) -> int:
    raw = raw.lower()
    return WORD_NUMBERS[raw] if raw in WORD_NUMBERS else int(raw)


def requirement_sentences(text: str):
    """Yield (sentence, optional) pairs. Text under a "Preferred qualifications",
    "Nice to have" or similar header is optional until the next required header,
    even when the posting runs its sections together without periods."""
    text = PAREN_NUMBER_RE.sub(lambda m: m.group(1) or m.group(2), text or "")
    marked = SECTION_HEADER_RE.sub(
        lambda m: ("\n\u0001" if m.group("optional") else "\n\u0002") + m.group(0), text
    )
    optional = False
    for sentence in SENTENCE_SPLIT_RE.split(marked):
        if sentence.startswith("\u0001"):
            optional = True
        elif sentence.startswith("\u0002"):
            optional = False
        sentence = sentence.lstrip("\u0001\u0002").strip()
        if sentence:
            yield sentence, optional


def sentence_required_years(sentence: str, strict_cues: bool = False) -> int | None:
    """Years a sentence demands of a Master's new grad, or None if it demands none."""
    if (SEPARATE_TRACK_RE.search(sentence) or HIGHER_LEVEL_RE.search(sentence)
            or sentence.rstrip().endswith("?")):
        return None  # another track, or an application question
    masters = MASTERS_YEARS_RE.search(sentence)
    if masters and not PREFERRED_CUE_RE.search(sentence):
        return _number(next(group for group in masters.groups() if group))
    if DEGREE_OR_YEARS_RE.search(sentence) or MASTERS_ALTERNATIVE_RE.search(sentence):
        return None  # the degree on its own qualifies
    years, cued = [], []
    figures = list(YEARS_RE.finditer(sentence))
    if re.match(r"^\W*or\b", sentence, re.I) or len(figures) >= 4:
        return None
    for index, match in enumerate(figures):
        low = _number(match.group("low"))
        high = match.group("high")
        start, end = match.start(), match.end()
        before = sentence[max(0, start - 45): start]
        following = figures[index + 1].start() if index + 1 < len(figures) else len(sentence)
        # "2 years required/ 4 years preferred": each figure keeps its own cue.
        after = re.split(r"[/|]", sentence[end: min(following, end + 100)], maxsplit=1)[0]
        if (low > 15 or COMPANY_HISTORY_RE.search(sentence[max(0, start - 30): start])
                or NOT_A_REQUIREMENT_BEFORE_RE.search(before) or NOT_A_REQUIREMENT_AFTER_RE.match(after)):
            continue
        hard = HARD_BEFORE_RE.search(sentence[max(0, start - 25): start]) or HARD_AFTER_RE.match(after)
        if not hard and (SOFT_BEFORE_RE.search(before) or SOFT_AFTER_RE.search(after)):
            continue  # "3+ years ... is a plus", "ideally 2 years"
        if high and low == 2 and _number(high) <= 3:
            low = 1  # "2-3 years" is a junior band
        phrase = match.group(0)
        window = sentence[max(0, match.start() - 50): match.end() + 80]
        if REQUIREMENT_CUE_RE.search(window):
            cued.append(low)
            years.append(low)
        elif re.search(r"\+|plus|[-\u2013]|\bto\b", phrase):
            years.append(low)  # "3+ years building ..." is a requirement too
    if not years:
        return None
    if NEW_GRAD_CREDIT_RE.search(sentence) and max(years) < 3:
        return None  # internships and research count
    if strict_cues:
        return max(cued) if cued else None
    return max(years)


def required_years(text: str, strict_cues: bool = False) -> int | None:
    """The strictest years-of-experience requirement in the posting. With
    strict_cues, only figures tied to "experience", "required", "minimum" count."""
    found = []
    under_higher_level = False
    for sentence, optional in requirement_sentences(text):
        if under_higher_level:  # the sentence after a bare "Level 3 -" belongs to it
            under_higher_level = False
            continue
        if HIGHER_LEVEL_RE.search(sentence):
            under_higher_level = len(sentence) < 20
            continue
        if not optional and (years := sentence_required_years(sentence, strict_cues)) is not None:
            found.append(years)
    return max(found) if found else None


def asks_for_too_much_experience(text: str, title: object = "") -> bool:
    new_grad_title = bool(NEW_GRAD_TITLE_RE.search(normalize_title(title)))
    years = required_years(text, strict_cues=new_grad_title)
    if years is not None:
        if years >= 3:
            return True
        if years == 2 and not new_grad_title:
            return True
    return any(
        asks_for_seniority(sentence) and not optional and not PREFERRED_CUE_RE.search(sentence)
        for sentence, optional in requirement_sentences(text)
    )


def asks_for_seniority(sentence: str) -> bool:
    match = SENIOR_PHRASE_RE.search(sentence)
    if not match or sentence.rstrip().endswith("?"):  # "How many years ... do you have?"
        return False
    return not NEGATED_BEFORE_RE.search(sentence[max(0, match.start() - 40): match.start()])


def matches(job: dict) -> bool:
    return rejection_reason(job) == "matched"


def rejection_reason(job: dict, now: int | None = None) -> str:
    if not job.get("active") or not job.get("is_visible", True):
        return "inactive"
    posted_at = freshness_timestamp(job)
    if posted_at is None:
        return "missing_posted_time"
    current_time = int(time.time()) if now is None else now
    age = current_time - posted_at
    if age < -FUTURE_TIMESTAMP_GRACE_SECONDS or age > MAX_JOB_AGE_SECONDS:
        return "outside_24_hours"
    if is_excluded_company(job):
        return "excluded_company"
    title = str(job.get("title", ""))
    title_reason = title_rejection(title)
    if title_reason:
        return title_reason
    description = str(job.get("description", ""))
    if asks_for_too_much_experience(f"{title}. {description}", title):
        return "too_much_experience"
    if not is_us_location(job.get("locations") or [], description):
        return "outside_us"
    if not description_mentions_citizenship_requirement(description):
        return "citizenship_requirement"
    if FILTER_NO_SPONSORSHIP and refuses_sponsorship(description):
        return "no_sponsorship"
    return "matched"


def stable_id(job: dict) -> str:
    value = str(job.get("id") or job.get("url") or json.dumps(job, sort_keys=True))
    return hashlib.sha256(value.encode()).hexdigest()


TRACKING_PARAMS = {"ref", "gh_src", "source", "src", "lever-source", "lever-origin"}


def canonical_url(job: dict) -> str:
    raw_url = str(job.get("url", ""))
    if not raw_url:
        return ""
    parsed = urllib.parse.urlsplit(raw_url)
    path = parsed.path.rstrip("/")
    if path.endswith("/application"):
        path = path.removesuffix("/application")
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query = [
        (key, value) for key, value in query
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ]
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), path, urllib.parse.urlencode(query), "")
    )


def job_fingerprint(job: dict) -> str:
    fields = [
        str(job.get("company_name", "")),
        str(job.get("title", "")),
        *sorted(str(location) for location in job.get("locations") or []),
    ]
    normalized = "|".join(re.sub(r"[^a-z0-9]+", " ", field.lower()).strip() for field in fields)
    return hashlib.sha256(normalized.encode()).hexdigest()


def connect_db() -> sqlite3.Connection:
    STATE_DIR.mkdir(exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS seen_jobs "
        "(id TEXT PRIMARY KEY, first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS seen_urls "
        "(url TEXT PRIMARY KEY, first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS initialized_boards "
        "(board_key TEXT PRIMARY KEY, initialized_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS seen_fingerprints "
        "(fingerprint TEXT PRIMARY KEY, first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS board_stats ("
        "board_key TEXT PRIMARY KEY, last_checked INTEGER NOT NULL, "
        "relevant_count INTEGER NOT NULL DEFAULT 0, match_count INTEGER NOT NULL DEFAULT 0, "
        "failure_count INTEGER NOT NULL DEFAULT 0)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS source_checks "
        "(source TEXT PRIMARY KEY, last_checked INTEGER NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS heartbeat "
        "(id INTEGER PRIMARY KEY CHECK (id = 1), last_run INTEGER NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS run_metrics ("
        "run_at INTEGER NOT NULL, source TEXT NOT NULL, fetched INTEGER NOT NULL, "
        "matched INTEGER NOT NULL, new_jobs INTEGER NOT NULL, failures INTEGER NOT NULL, "
        "rejections TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS http_cache (url TEXT PRIMARY KEY, etag TEXT)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS board_etags (board_key TEXT PRIMARY KEY, etag TEXT)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS observed_source_jobs ("
        "source TEXT NOT NULL, job_id TEXT NOT NULL, "
        "first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY(source, job_id))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS discovered_companies ("
        "company TEXT PRIMARY KEY, board_key TEXT NOT NULL DEFAULT '', tried_at INTEGER NOT NULL)"
    )
    return connection


def loose_fingerprint(job: dict) -> str:
    company = normalize_company(job.get("company_name"))
    title = re.sub(r"[^a-z0-9]+", " ", str(job.get("title", "")).lower()).strip()
    return hashlib.sha256(f"loose|{company}|{title}".encode()).hexdigest()


def job_seen(connection: sqlite3.Connection, job: dict) -> bool:
    if connection.execute(
        "SELECT 1 FROM seen_jobs WHERE id = ?", (stable_id(job),)
    ).fetchone():
        return True
    if connection.execute(
        "SELECT 1 FROM seen_fingerprints WHERE fingerprint IN (?, ?)",
        (job_fingerprint(job), loose_fingerprint(job)),
    ).fetchone():
        return True
    url = canonical_url(job)
    return bool(url and connection.execute(
        "SELECT 1 FROM seen_urls WHERE url = ?", (url,)
    ).fetchone())


def record_jobs(connection: sqlite3.Connection, jobs: list[dict]) -> None:
    connection.executemany(
        "INSERT OR IGNORE INTO seen_jobs(id) VALUES (?)",
        [(stable_id(job),) for job in jobs],
    )
    connection.executemany(
        "INSERT OR IGNORE INTO seen_urls(url) VALUES (?)",
        [(url,) for job in jobs if (url := canonical_url(job))],
    )
    connection.executemany(
        "INSERT OR IGNORE INTO seen_fingerprints(fingerprint) VALUES (?)",
        [(fingerprint,) for job in jobs for fingerprint in (job_fingerprint(job), loose_fingerprint(job))],
    )


def load_boards() -> list[dict]:
    path = BOARDS_PATH if BOARDS_PATH.exists() else BOOTSTRAP_BOARDS_PATH
    boards = json.loads(path.read_text()) if path.exists() else []
    denied = load_board_denylist()
    return [
        board for board in boards
        if board.get("provider") in SUPPORTED_PROVIDERS and registry_key(board) not in denied
    ]


def load_feeds() -> list[dict]:
    path = FEEDS_PATH if FEEDS_PATH.exists() else BOOTSTRAP_FEEDS_PATH
    feeds = json.loads(path.read_text()) if path.exists() else []
    return [
        feed for feed in feeds
        if feed.get("name") and feed.get("url") and feed.get("approved") is True
    ]


def board_interval_seconds(relevant_count: int, match_count: int, provider: str = "") -> int:
    # Unchanged boards answer 304 (or a tiny Workday page), so polling is cheap;
    # boards with roles in our area are checked on every run.
    if match_count > 0 or relevant_count > 0:
        return HOT_POLL_SECONDS
    return PROVIDER_BASE_POLL_SECONDS.get(provider, BASE_POLL_SECONDS)


def jittered(seconds: int, board_key: str) -> int:
    """Spread boards over +-25% of their interval (stable per board) so they don't
    all come due on the same run."""
    fraction = int(hashlib.sha256(board_key.encode()).hexdigest()[:4], 16) / 0xFFFF
    return int(seconds * (0.75 + 0.5 * fraction))


FAILURE_PARK_COUNT = 10
FAILURE_PARK_SECONDS = 7 * 24 * 60 * 60


def failure_retry_seconds(failure_count: int) -> int:
    """Retry a failing board after 5 min, 10 min, 20 min and so on, up to a day. Only a
    board that has failed for about 42 hours straight is moved to weekly checks. (It
    used to take 3 failures, so Workday's hour of maintenance pages on 2026-11-21
    benched 1,273 Workday boards for a week.)"""
    if failure_count >= FAILURE_PARK_COUNT:
        return FAILURE_PARK_SECONDS
    return min(5 * 60 * (2 ** max(failure_count - 1, 0)), 24 * 60 * 60)

def select_due_boards(
    connection: sqlite3.Connection,
    boards: list[dict],
    now: int | None = None,
) -> list[dict]:
    current_time = int(time.time()) if now is None else now
    stats = {
        row[0]: {
            "last_checked": row[1],
            "relevant_count": row[2],
            "match_count": row[3],
            "failure_count": row[4],
        }
        for row in connection.execute(
            "SELECT board_key, last_checked, relevant_count, match_count, failure_count "
            "FROM board_stats"
        )
    }
    due = []
    for board in boards:
        board_key = f'{board["provider"]}:{board["slug"]}'
        board_stats = stats.get(board_key)
        if board_stats is None:
            next_check = 0
        elif board_stats["failure_count"]:
            next_check = board_stats["last_checked"] + failure_retry_seconds(
                board_stats["failure_count"]
            )
        else:
            next_check = board_stats["last_checked"] + jittered(board_interval_seconds(
                board_stats["relevant_count"], board_stats["match_count"], board["provider"]
            ), board_key)
        if next_check <= current_time:
            due.append((next_check, board_key, board))
    due.sort(key=lambda item: (item[0], item[1]))
    picked, taken = [], Counter()
    for _, _, board in due:
        cap = PROVIDER_RUN_CAPS.get(board["provider"])
        if cap is not None:
            if taken[board["provider"]] >= cap:
                continue
            taken[board["provider"]] += 1
        picked.append(board)
        if len(picked) >= ATS_BATCH_SIZE:
            break
    return picked


def record_board_success(
    connection: sqlite3.Connection,
    board: dict,
    relevant_count: int,
    match_count: int,
    checked_at: int,
) -> None:
    board_key = f'{board["provider"]}:{board["slug"]}'
    connection.execute(
        "INSERT INTO board_stats(board_key, last_checked, relevant_count, match_count, failure_count) "
        "VALUES (?, ?, ?, ?, 0) ON CONFLICT(board_key) DO UPDATE SET "
        "last_checked=excluded.last_checked, relevant_count=excluded.relevant_count, "
        "match_count=excluded.match_count, failure_count=0",
        (board_key, checked_at, relevant_count, match_count),
    )


def record_board_failure(
    connection: sqlite3.Connection, board: dict, checked_at: int
) -> None:
    board_key = f'{board["provider"]}:{board["slug"]}'
    connection.execute(
        "INSERT INTO board_stats(board_key, last_checked, failure_count) VALUES (?, ?, 1) "
        "ON CONFLICT(board_key) DO UPDATE SET "
        "last_checked=excluded.last_checked, failure_count=failure_count+1",
        (board_key, checked_at),
    )


def record_board_unreachable(
    connection: sqlite3.Connection, board: dict, checked_at: int
) -> None:
    """Count a lone network error as a check that found nothing, not a board failure."""
    board_key = f'{board["provider"]}:{board["slug"]}'
    connection.execute(
        "INSERT INTO board_stats(board_key, last_checked) VALUES (?, ?) "
        "ON CONFLICT(board_key) DO UPDATE SET last_checked=excluded.last_checked",
        (board_key, checked_at),
    )


def is_network_error(exc: BaseException) -> bool:
    """True for errors that say nothing about the board: DNS, resets, TLS, timeouts."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    return isinstance(exc, (
        urllib.error.URLError,
        socket.timeout,
        TimeoutError,
        ConnectionError,
        ssl.SSLError,
        http.client.IncompleteRead,
    ))


TRANSIENT_HTTP_STATUSES = {429, 502, 503, 504}


def is_transient_http_error(exc: BaseException) -> bool:
    """Throttling or a gateway hiccup: retry later without counting it against the board."""
    return isinstance(exc, urllib.error.HTTPError) and exc.code in TRANSIENT_HTTP_STATUSES


def is_missing_board_error(exc: BaseException) -> bool:
    return isinstance(exc, urllib.error.HTTPError) and exc.code in {404, 410}


def network_outage(success_count: int, unreachable_count: int) -> bool:
    """A batch where network errors outnumber successes means we were offline."""
    if unreachable_count == 0:
        return False
    return success_count == 0 or unreachable_count >= max(3, success_count)


def network_available(hosts: tuple[str, ...] = NETWORK_CHECK_HOSTS) -> bool:
    for host in hosts:
        try:
            socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        except OSError:
            continue
        return True
    return False


def wait_for_network(
    hosts: tuple[str, ...] = NETWORK_CHECK_HOSTS,
    timeout: float = NETWORK_WAIT_SECONDS,
    interval: float = NETWORK_RETRY_SECONDS,
    sleep=time.sleep,
    clock=time.monotonic,
) -> bool:
    deadline = clock() + timeout
    while not network_available(hosts):
        if clock() >= deadline:
            return False
        sleep(interval)
    return True


# Block-level tags end a line, so each bullet of a requirements list stays its own
# sentence. Flattened into one line, a "nice to have" in one bullet used to cancel
# the "5+ years" in the bullet next to it.
BLOCK_TAG_RE = re.compile(r"<\s*(?:br|li|/li|/p|/div|/h[1-6]|/tr|/ul|/ol|/section)\b[^>]*>", re.I)


def plain_text(value: str) -> str:
    decoded = html.unescape(html.unescape(value or ""))
    text = re.sub(r"<[^>]+>", " ", BLOCK_TAG_RE.sub("\n", decoded))
    text = re.sub(r"[^\S\n]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def parse_job_datetime(value: object) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(value / 1000 if value > 10**12 else value)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        numeric = int(text)
        return int(numeric / 1000 if numeric > 10**12 else numeric)
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    elif text.endswith((" UTC", " GMT")):  # Recruitee: "2026-11-19 16:00:31 UTC"
        text = f"{text[:-4]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def experience_summary(job: dict) -> str:
    title = str(job.get("title", "")).lower()
    description = str(job.get("description", "")).lower()
    text = f"{title} {description}"
    if any(term in text for term in ("new grad", "new graduate", "graduate", "entry level", "entry-level", "early career", "campus hire")):
        return "New grad / entry level"
    match = re.search(
        r"\b(?:0\s*(?:-|to)\s*2|1\s*(?:-|to)\s*2|2\s*(?:-|to)\s*4)\s*years?\b",
        text,
    )
    if match:
        return match.group(0).replace("  ", " ")
    if "junior" in text or "associate" in text or "i" in title.split():
        return "Junior / entry level"
    return "Entry level"


try:
    from zoneinfo import ZoneInfo
    DISPLAY_TZ = ZoneInfo("America/New_York")
except Exception:  # no tz database: fall back to UTC
    DISPLAY_TZ = timezone.utc


def posted_label(job: dict, now: int | None = None) -> str:
    """When the company posted the job (not when the watcher found it)."""
    current_time = int(time.time()) if now is None else now
    precision = job.get("posted_precision", "time")
    timestamp = job_posted_timestamp(job)
    if timestamp is None:
        detected = parse_job_datetime(job.get("detected_at"))
        seen = f" (seen {_ago(current_time - detected)})" if detected else ""
        return f"Not published{seen}"
    if precision == "date":
        day = datetime.fromtimestamp(timestamp, timezone.utc)
        return f"{day:%b} {day.day}"
    local = datetime.fromtimestamp(timestamp, DISPLAY_TZ)
    zone = "ET" if DISPLAY_TZ is not timezone.utc else "UTC"
    stamp = f"{local:%b} {local.day}, {local.hour % 12 or 12}:{local:%M} {local:%p} {zone}"
    if precision == "listed":
        return f"Listed {_ago(current_time - timestamp)} on Simplify ({stamp})"
    return f"{_ago(current_time - timestamp)} · {stamp}"


def _ago(seconds: int) -> str:
    seconds = max(int(seconds), 0)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 172800:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def relative_posted_time(job: dict, now: int | None = None) -> str:
    if job.get("posted_display"):
        return str(job["posted_display"])
    current_time = int(time.time()) if now is None else now
    posted_at = job_posted_timestamp(job)
    if posted_at is None:
        return "Unknown"
    age = max(current_time - posted_at, 0)
    if age < 60:
        return "Just now"
    minutes = age // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    return f"{hours}h ago"


def role_category(job: dict) -> str:
    title = str(job.get("title", "")).lower()
    description = str(job.get("description", "")).lower()
    text = f"{title} {description}"
    categories = [
        ("robotics", (
            "robotics", "perception engineer", "autonomy", "control systems",
        )),
        ("ml", (
            "machine learning engineer", "ml engineer", "mlops", "ml ops",
            "ml platform", "ml infrastructure", "ml research",
        )),
        ("ai", (
            "ai engineer", "artificial intelligence", "genai", "gen ai",
            "llm", "inference engineer", "nlp engineer", "prompt", "rag",
        )),
        ("data_science", (
            "data scientist", "decision scientist", "applied scientist",
            "research scientist", "scientist", "experiment", "ab test",
        )),
        ("data", (
            "data engineer", "analytics engineer", "data analyst",
            "business intelligence", "bi engineer", "analytics",
        )),
        ("sde", (
            "software engineer", "software developer", "backend engineer",
            "back-end engineer", "frontend engineer", "front-end engineer",
            "full stack engineer", "full-stack engineer", "platform engineer",
            "infra engineer", "infrastructure engineer", "devops engineer",
            "site reliability engineer", "distributed systems engineer",
            "security engineer", "qa automation engineer", "sdet",
        )),
    ]
    for label, terms in categories:
        if any(term in text for term in terms):
            return label
    return "other"


def job_posted_timestamp(job: dict) -> int | None:
    for key in (
        "posted_at",
        "published_at",
        "publishedAt",
        "updated_at",
        "updatedAt",
        "created_at",
        "createdAt",
        "date_posted",
        "datePosted",
        "released_at",
        "releasedAt",
        "created",
        "releasedDate",
        "releaseDate",
        "postedDate",
    ):
        timestamp = parse_job_datetime(job.get(key))
        if timestamp is not None:
            return timestamp
    return None


def freshness_timestamp(job: dict) -> int | None:
    """When the job became visible: first-seen time for date-only or undated
    postings, otherwise the posting time."""
    return parse_job_datetime(job.get("detected_at")) or job_posted_timestamp(job)


def job_is_recent(job: dict, now: int | None = None) -> bool:
    current_time = int(time.time()) if now is None else now
    posted_at = freshness_timestamp(job)
    if posted_at is None:
        return False
    age = current_time - posted_at
    return -FUTURE_TIMESTAMP_GRACE_SECONDS <= age <= MAX_JOB_AGE_SECONDS


def source_timestamp_is_recent(value: object, now: int | None = None) -> bool:
    current_time = int(time.time()) if now is None else now
    timestamp = parse_job_datetime(value)
    if timestamp is None:
        return False
    age = current_time - timestamp
    return -FUTURE_TIMESTAMP_GRACE_SECONDS <= age <= MAX_JOB_AGE_SECONDS


def company_from_slug(slug: str) -> str:
    return re.sub(r"[-_]+", " ", slug).title()


def direct_job(
    board: dict,
    job_id: object,
    title: str,
    locations: list[str],
    url: str,
    description: str,
    posted_at: object | None = None,
) -> dict:
    board_key = f'{board["provider"]}:{board["slug"]}'
    return {
        "source": "direct-ats",
        "board_key": board_key,
        "id": f"{board_key}:{job_id}",
        "title": title,
        "company_name": board_company(board),
        "locations": [location for location in locations if location],
        "url": url,
        "description": description,
        "posted_at": posted_at,
        "active": True,
        "is_visible": True,
    }


class NotModified(Exception):
    """The board's list endpoint answered 304: nothing changed since the last poll."""


def fetch_json(url: str, data: bytes | None = None, board: dict | None = None) -> object:
    """GET (or POST) JSON with gzip. With a board, send its ETag and remember the new one."""
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": "personal-new-grad-job-watcher/1.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    etag = board.get("_etag") if board is not None else None
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            if board is not None and response.headers.get("ETag"):
                board["_new_etag"] = response.headers["ETag"]
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and etag:
            raise NotModified(url) from None
        raise


def fetch_direct_board(board: dict) -> tuple[dict, list[dict]]:
    try:
        return board, read_board(board)
    except NotModified:
        board["_not_modified"] = True
        return board, []


def quoted_slug(board: dict) -> str:
    """The board name for a URL path. Decoded first, so a name harvested still
    encoded ("Hippocratic%20AI") is not sent as "Hippocratic%2520AI" and 404."""
    return urllib.parse.quote(urllib.parse.unquote(str(board["slug"])), safe="")


def read_board(board: dict) -> list[dict]:
    provider = board["provider"]
    if provider in CAREER_SITE_FETCHERS:
        return CAREER_SITE_FETCHERS[provider](board, int(time.time()))
    slug = quoted_slug(board)
    normalized = []
    if provider in {"lever", "lever-eu"}:
        domain = "api.eu.lever.co" if provider == "lever-eu" else "api.lever.co"
        payload = fetch_json(f"https://{domain}/v0/postings/{slug}?mode=json", board=board)
        for item in payload:
            posted_at = item.get("createdAt") or item.get("created_at") or item.get("updatedAt")
            if not source_timestamp_is_recent(posted_at):
                continue
            categories = item.get("categories") or {}
            locations = categories.get("allLocations") or [categories.get("location", "")]
            if item.get("country") == "US":
                locations = [*locations, "United States"]
            # Requirements ("Qualifications", "What you'll need") live in `lists`,
            # not in descriptionPlain.
            sections = [
                f'{section.get("text", "")}\n{plain_text(str(section.get("content", "")))}'
                for section in item.get("lists") or [] if isinstance(section, dict)
            ]
            description = "\n".join(filter(None, [
                str(item.get("openingPlain", "")),
                str(item.get("descriptionPlain", "")),
                *sections,
                str(item.get("additionalPlain", "")),
            ]))
            normalized.append(direct_job(
                board,
                item.get("id"),
                str(item.get("text", "")),
                [str(location) for location in locations],
                str(item.get("hostedUrl", "")),
                description,
                posted_at,
            ))
    elif provider == "ashby":
        try:
            payload = fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", board=board)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            return fetch_ashby_page_board(board, int(time.time()), exc)
        for item in payload.get("jobs", []):
            if not item.get("isListed", True):
                continue
            posted_at = item.get("publishedAt") or item.get("published_at")
            if not source_timestamp_is_recent(posted_at):
                continue
            secondary = [
                str(location.get("location", ""))
                for location in item.get("secondaryLocations") or []
            ]
            addresses = [item.get("address") or {}] + [
                location.get("address") or {}
                for location in item.get("secondaryLocations") or []
            ]
            countries = [
                str((address.get("postalAddress") or address).get("addressCountry", ""))
                for address in addresses
            ]
            url = str(item.get("jobUrl") or item.get("applyUrl") or "")
            job_id = urllib.parse.urlsplit(url).path.rstrip("/").split("/")[-1]
            normalized.append(direct_job(
                board,
                job_id,
                str(item.get("title", "")),
                [str(item.get("location", "")), *secondary, *countries],
                url,
                str(item.get("descriptionPlain", "")),
                posted_at,
            ))
    elif provider == "recruitee":
        payload = fetch_json(f"https://{slug}.recruitee.com/api/offers/")
        items = payload.get("offers", payload if isinstance(payload, list) else [])
        for item in items:
            location = item.get("location") or {}
            if isinstance(location, dict):
                location = location.get("name") or location.get("city") or ""
            locations = [str(location)]
            locations.extend(
                str(value.get("name") if isinstance(value, dict) else value)
                for value in item.get("locations") or []
            )
            if item.get("remote"):
                locations.append("Remote")
            normalized.append(direct_job(
                board,
                item.get("id") or item.get("slug"),
                str(item.get("title", "")),
                locations,
                str(item.get("careers_url") or item.get("url") or ""),
                plain_text(str(item.get("description") or item.get("description_html") or "")),
                item.get("published_at") or item.get("updated_at") or item.get("created_at"),
            ))
    elif provider == "workable":
        payload = fetch_json(
            f"https://www.workable.com/api/accounts/{slug}?details=true", board=board
        )
        for item in payload.get("jobs", []):
            locations = []
            for location in item.get("locations") or []:
                if isinstance(location, dict):
                    locations.append(", ".join(filter(None, [
                        str(location.get("city", "")),
                        str(location.get("region", "")),
                        str(location.get("country", "")),
                    ])))
            locations.append(", ".join(filter(None, [
                str(item.get("city", "")),
                str(item.get("state", "")),
                str(item.get("country", "")),
            ])))
            if item.get("telecommuting") and str(item.get("country", "")).lower() in {
                "us", "usa", "united states"
            }:
                locations.append("Remote in USA")
            description = " ".join(filter(None, [
                str(item.get("experience", "")),
                str(item.get("education", "")),
                plain_text(str(item.get("description", ""))),
            ]))
            job = direct_job(
                board,
                item.get("shortcode") or item.get("id"),
                str(item.get("title", "")),
                locations,
                str(item.get("url") or item.get("shortlink") or ""),
                description,
                item.get("published_on") or item.get("created_at"),
            )
            job["company_name"] = str(payload.get("name") or company_from_slug(board["slug"]))
            normalized.append(job)
    return normalized


# --- Career-site readers ----------------------------------------------------------
# Workday, Oracle Recruiting, BambooHR, Rippling, JazzHR and Jobvite. Each reads the
# same unauthenticated JSON, XML or HTML that the company's public careers page
# loads. Readers marked DETAIL list cheaply, then fetch the full posting only for job
# IDs they have not seen before and whose title passes the filter. The first poll of
# a board just records the IDs that exist (the silent baseline) without fetching any
# details.

DETAIL_PROVIDERS = {
    "greenhouse", "smartrecruiters", "workday", "oracle", "bamboohr", "rippling", "jobvite",
    "amazon", "google", "apple", "meta", "eightfold", "icims", "ukg", "yc",
    "ashby",  # only its job-page fallback (fetch_ashby_page_board) uses the known IDs
}
MAX_DETAIL_FETCHES_PER_BOARD = 25
WORKDAY_PAGE_SIZE = 20
WORKDAY_MAX_PAGES = 5
FRESH_DATE_SECONDS = 2 * 24 * 60 * 60


def board_company(board: dict) -> str:
    if board.get("company"):
        return str(board["company"])
    slug = str(board["slug"])
    if "/" in slug:
        parts = slug.split("/")
        slug = parts[1] if board.get("provider") == "workday" and len(parts) > 2 else parts[0].split(".")[0]
    return company_from_slug(slug)


DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def with_posting(job: dict, value: object, now: int) -> dict:
    """Keep the source's real posting time for display. When the source gives only a
    date (or nothing), freshness comes from when we first saw the job: a job first
    seen within two days of its posting date was just posted."""
    timestamp = parse_job_datetime(value)
    job["posted_at"] = value if timestamp is not None else None
    if timestamp is None:
        job["posted_precision"] = "unknown"
        job["detected_at"] = now
    elif DATE_ONLY_RE.match(str(value).strip()):
        job["posted_precision"] = "date"
        if now - timestamp <= FRESH_DATE_SECONDS:
            job["detected_at"] = now
    else:
        job["posted_precision"] = "time"
    return job


def workday_posted_days(text: object) -> int:
    value = str(text or "").lower()
    if "today" in value or "just" in value:
        return 0
    if "yesterday" in value:
        return 1
    match = re.search(r"(\d+)", value)
    return int(match.group(1)) if match else 99


class DetailPlan:
    """Bookkeeping for one board: which IDs were handled and which need details."""

    def __init__(self, board: dict):
        self.board = board
        self.known = board.get("_known_ids") or frozenset()
        self.baseline = bool(board.get("_baseline"))
        self.handled: list[str] = []
        self.fresh: list[tuple] = []

    def consider(self, job_id: object, title: object, recent: bool = True, payload=None,
                 screen_title: bool = True, just_posted: bool = False) -> None:
        """screen_title=False is for lists that carry no titles (Meta's sitemap): the
        role filter then runs on the fetched details instead. just_posted says the list
        itself dates the job within the last day: on a board's first poll only those
        jobs get details (so they can be alerted); the rest are just recorded."""
        job_id = str(job_id)
        if not job_id or job_id in self.known:
            if job_id:
                self.handled.append(job_id)
            return
        if (self.baseline and not just_posted) or not recent or (screen_title and title_rejection(title)):
            self.handled.append(job_id)
            return
        self.fresh.append((job_id, payload))

    def details(self, fetch_one, limit: int | None = None) -> list[dict]:
        jobs = []
        for job_id, payload in self.fresh[:limit or MAX_DETAIL_FETCHES_PER_BOARD]:
            try:
                job = fetch_one(job_id, payload)
            except Exception as exc:
                print(f"Detail fetch failed board={self.board['provider']}:{self.board['slug']} "
                      f"id={job_id} error={exc}", file=sys.stderr)
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                    break  # the site asked us to slow down: the rest wait for the next run
                continue  # left unhandled, so it is retried next run
            self.handled.append(job_id)
            if job:
                jobs.append(job)
        self.board["_listed_ids"] = self.handled
        unprocessed = {job_id for job_id, _ in self.fresh} - set(self.handled)
        self.board["_pending_details"] = len(unprocessed)
        if unprocessed:
            self.board.pop("_new_etag", None)  # poll the full list again next run
        return jobs


WORKDAY_HOST_SPACING_SECONDS = 0.35
# Hosts that answer 429 after a few requests. On 2026-11-26, four workers starting
# wd3 boards 0.35 s apart got about four boards a run before the first 429 (which
# closes the host for the run), so a full pass over its 217 boards took about three
# hours. Read one at a time at 5 s, wd3 answered 12 in a row once, 6 another time.
WORKDAY_SLOW_HOST_SPACING_SECONDS = {
    "wd3.myworkdayjobs.com": 5.0,
    "wd103.myworkdayjobs.com": 5.0,
}
# Each host has its own lane that reads its boards oldest due first: one at a time on
# a slow host, a few at a time elsewhere, so a slow host never holds up the others.
# A lane starts no new board after this many seconds; the rest stay due for the
# next run.
WORKDAY_FAST_HOST_WORKERS = 3
WORKDAY_HOST_BUDGET_SECONDS = 120
WORKDAY_HOST_BUSY = "Workday host busy this run"
_workday_lock = threading.Lock()
_workday_next_slot: dict[str, float] = {}
_workday_throttled: set[str] = set()


def workday_host(url_or_slug: str) -> str:
    """The shared Workday host: acme.wd3.myworkdayjobs.com -> wd3.myworkdayjobs.com."""
    netloc = urllib.parse.urlsplit(url_or_slug).netloc or str(url_or_slug).split("/", 1)[0]
    return netloc.split(".", 1)[-1]


def workday_host_busy(url: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, 429, WORKDAY_HOST_BUSY, None, None)


def workday_fetch(url: str, data: bytes | None = None) -> object:
    """Pace requests per Workday host (tenants share hosts; wd3 throttles hardest).
    After a 429 the host is done for this run: its boards are deferred (transient)
    and polled on the next run instead of retried."""
    host = workday_host(url)
    with _workday_lock:
        if host in _workday_throttled:
            raise workday_host_busy(url)
        spacing = WORKDAY_SLOW_HOST_SPACING_SECONDS.get(host, WORKDAY_HOST_SPACING_SECONDS)
        now = time.monotonic()
        start = max(now, _workday_next_slot.get(host, 0.0))
        _workday_next_slot[host] = start + spacing
    if start > now:
        time.sleep(start - now)
    try:
        return fetch_json(url, data)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            with _workday_lock:
                _workday_throttled.add(host)
        raise
    except ValueError:
        # The CXS API answers JSON, or a JSON error for a dead tenant (404, 422).
        # A 200 that is not JSON is Workday's maintenance page, as across wd1, wd3
        # and wd5 on 2026-11-21: retry later, without counting it against the board.
        raise urllib.error.HTTPError(
            url, 503, "Workday answered with a non-JSON page (maintenance)", None, None
        ) from None


def fetch_workday_board(board: dict, now: int) -> list[dict]:
    host, tenant, site = str(board["slug"]).split("/", 2)
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    plan = DetailPlan(board)
    for page in range(WORKDAY_MAX_PAGES):
        payload = workday_fetch(f"{base}/jobs", json.dumps({
            "appliedFacets": {}, "limit": WORKDAY_PAGE_SIZE,
            "offset": page * WORKDAY_PAGE_SIZE, "searchText": "",
        }).encode())
        postings = payload.get("jobPostings") or []
        for posting in postings:
            path = str(posting.get("externalPath") or "")
            if path:
                plan.consider(
                    path.rstrip("/").rsplit("/", 1)[-1], posting.get("title"),
                    workday_posted_days(posting.get("postedOn")) <= 1, (path, posting),
                    just_posted=workday_posted_days(posting.get("postedOn")) == 0,
                )
        ages = [workday_posted_days(posting.get("postedOn")) for posting in postings]
        if (not postings or min(ages) > 1 or plan.baseline
                or (page + 1) * WORKDAY_PAGE_SIZE >= int(payload.get("total") or 0)):
            break

    def one(job_id, payload):
        path, posting = payload
        info = (workday_fetch(base + path) or {}).get("jobPostingInfo") or {}
        locations = [info.get("location") or posting.get("locationsText")]
        locations += [str(value) for value in info.get("additionalLocations") or []]
        locations.append((info.get("country") or {}).get("descriptor"))
        return with_posting(direct_job(
            board, job_id, str(info.get("title") or posting.get("title") or ""),
            [str(value) for value in locations if value],
            str(info.get("externalUrl") or f"https://{host}/{site}{path}"),
            plain_text(str(info.get("jobDescription") or "")),
            None,
        ), info.get("startDate"), now)

    return plan.details(one)


def fetch_oracle_board(board: dict, now: int) -> list[dict]:
    host, site = str(board["slug"]).split("/", 1)
    api = f"https://{host}/hcmRestApi/resources/latest"
    payload = fetch_json(
        f"{api}/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations"
        f"&finder=findReqs;siteNumber={site},limit=50,sortBy=POSTING_DATES_DESC"
    )
    items = (payload.get("items") or [{}])[0].get("requisitionList") or []
    plan = DetailPlan(board)
    for item in items:
        posted = parse_job_datetime(item.get("PostedDate"))
        plan.consider(item.get("Id"), item.get("Title"),
                      posted is None or now - posted <= FRESH_DATE_SECONDS, item,
                      just_posted=in_alert_window(posted, now))

    def one(job_id, item):
        detail = (fetch_json(
            f"{api}/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
            f"&finder=ById;Id=%22{urllib.parse.quote(job_id)}%22,siteNumber={site}"
        ).get("items") or [{}])[0]
        country = str(item.get("PrimaryLocationCountry") or "").upper()
        locations = [item.get("PrimaryLocation"), "United States" if country == "US" else ""]
        locations += [
            value.get("Name") or value.get("LocationName") or ""
            for value in item.get("secondaryLocations") or [] if isinstance(value, dict)
        ]
        description = " ".join(plain_text(str(detail.get(key) or "")) for key in (
            "ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr",
        ))
        return with_posting(direct_job(
            board, job_id, str(item.get("Title") or ""),
            [str(value) for value in locations if value],
            f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{job_id}",
            description or plain_text(str(item.get("ShortDescriptionStr") or "")),
            None,
        ), item.get("PostedDate"), now)

    return plan.details(one)


def fetch_bamboohr_board(board: dict, now: int) -> list[dict]:
    base = f'https://{board["slug"]}.bamboohr.com/careers'
    plan = DetailPlan(board)
    for item in fetch_json(f"{base}/list").get("result") or []:
        plan.consider(item.get("id"), item.get("jobOpeningName"), True, item)

    def one(job_id, item):
        opening = (fetch_json(f"{base}/{job_id}/detail").get("result") or {}).get("jobOpening") or {}
        location = opening.get("location") or {}
        ats = opening.get("atsLocation") or {}
        locations = [
            ", ".join(filter(None, [location.get("city"), location.get("state"), location.get("addressCountry")])),
            ", ".join(filter(None, [ats.get("city"), ats.get("state"), ats.get("country")])),
        ]
        if item.get("isRemote"):
            locations.append("Remote")
        return with_posting(direct_job(
            board, job_id, str(opening.get("jobOpeningName") or item.get("jobOpeningName") or ""),
            [value for value in locations if value],
            str(opening.get("jobOpeningShareUrl") or f"{base}/{job_id}"),
            " ".join(filter(None, [
                str(opening.get("minimumExperience") or ""),
                plain_text(str(opening.get("description") or "")),
            ])),
            None,
        ), opening.get("datePosted"), now)

    return plan.details(one)


def fetch_rippling_board(board: dict, now: int) -> list[dict]:
    base = f'https://api.rippling.com/platform/api/ats/v1/board/{urllib.parse.quote(str(board["slug"]))}/jobs'
    plan = DetailPlan(board)
    for item in fetch_json(base) or []:
        plan.consider(item.get("uuid"), item.get("name"), True, item)

    def one(job_id, item):
        detail = fetch_json(f"{base}/{job_id}") or {}
        description = detail.get("description") or ""
        if isinstance(description, dict):
            description = " ".join(str(value or "") for value in description.values())
        locations = [str(value) for value in detail.get("workLocations") or []]
        locations.append(str((item.get("workLocation") or {}).get("label") or ""))
        job = with_posting(direct_job(
            board, job_id, str(detail.get("name") or item.get("name") or ""),
            [value for value in locations if value],
            str(detail.get("url") or item.get("url") or ""),
            plain_text(str(description)),
            None,
        ), detail.get("createdOn"), now)
        if detail.get("companyName") and not board.get("company"):
            job["company_name"] = str(detail["companyName"])
        return job

    return plan.details(one)


JOBVITE_ROW_RE = re.compile(
    r'<a href="(/[^"/]+/job/([^"/?#]+))[^"]*"[^>]*>(.*?)</a>\s*</td>\s*'
    r'(?:<td class="jv-job-list-location">(.*?)</td>)?',
    re.S,
)


def fetch_jobvite_board(board: dict, now: int) -> list[dict]:
    slug = urllib.parse.quote(str(board["slug"]))
    page = fetch_text(f"https://jobs.jobvite.com/{slug}/jobs")
    plan = DetailPlan(board)
    for path, job_id, title, location in JOBVITE_ROW_RE.findall(page):
        plan.consider(job_id, plain_text(title), True, (path, plain_text(title), plain_text(location or "")))

    def one(job_id, payload):
        path, title, location = payload
        detail = fetch_text(f"https://jobs.jobvite.com{path}")
        match = re.search(r'<div class="jv-job-detail-description"[^>]*>(.*?)<div class="jv-job-detail-bottom', detail, re.S)
        return with_posting(direct_job(
            board, job_id, title, [location],
            f"https://jobs.jobvite.com{path}",
            plain_text(match.group(1) if match else detail),
            None,
        ), None, now)  # Jobvite publishes no date; first seen is the best signal

    return plan.details(one)


def fetch_jazzhr_board(board: dict, now: int) -> list[dict]:
    feed = fetch_text(f'https://app.jazz.co/feeds/export/jobs/{urllib.parse.quote(str(board["slug"]))}')
    root = ET.fromstring(feed.encode())
    company = (root.findtext("company") or "").strip()
    jobs = []
    for item in root.iter("job"):
        if (item.findtext("status") or "Open").strip().lower() != "open":
            continue
        job_id = (item.findtext("id") or "").strip()
        stamp = re.search(r"job_(\d{14})_", job_id)
        posted = (
            datetime.strptime(stamp.group(1), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()
            if stamp else None
        )
        if not source_timestamp_is_recent(posted, now):
            continue
        location = ", ".join(filter(None, [
            (item.findtext(tag) or "").strip() for tag in ("city", "state", "country")
        ]))
        job = direct_job(
            board, job_id, (item.findtext("title") or "").strip(), [location],
            (item.findtext("url") or "").strip(),
            " ".join(filter(None, [
                (item.findtext("experience") or "").strip(),
                plain_text(item.findtext("description") or ""),
            ])),
            posted,
        )
        if company and not board.get("company"):
            job["company_name"] = company
        jobs.append(job)
    return jobs


def fetch_greenhouse_board(board: dict, now: int) -> list[dict]:
    base = f'https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(str(board["slug"]), safe="")}/jobs'
    payload = fetch_json(base, board=board)
    plan = DetailPlan(board)
    for item in payload.get("jobs") or []:
        published = parse_job_datetime(item.get("first_published") or item.get("updated_at"))
        plan.consider(item.get("id"), item.get("title"),
                      published is not None and now - published <= MAX_JOB_AGE_SECONDS, item,
                      just_posted=in_alert_window(published, now))

    def one(job_id, item):
        detail = fetch_json(f"{base}/{job_id}") or {}
        job = direct_job(
            board, job_id, str(detail.get("title") or item.get("title") or ""),
            [str((detail.get("location") or item.get("location") or {}).get("name", ""))],
            str(detail.get("absolute_url") or item.get("absolute_url") or ""),
            plain_text(str(detail.get("content") or "")),
            item.get("first_published") or detail.get("first_published") or item.get("updated_at"),
        )
        if item.get("company_name") and not board.get("company"):
            job["company_name"] = str(item["company_name"])
        return job

    return plan.details(one)


def fetch_smartrecruiters_board(board: dict, now: int) -> list[dict]:
    slug = urllib.parse.quote(str(board["slug"]), safe="")
    api = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
    plan = DetailPlan(board)
    offset = 0
    while offset < 300:
        payload = fetch_json(f"{api}?limit=100&offset={offset}&country=us")
        items = payload.get("content") or []
        for item in items:
            posted = item.get("releasedDate") or item.get("releaseDate") or item.get("createdOn")
            plan.consider(item.get("id"), item.get("name"), source_timestamp_is_recent(posted, now), item,
                          just_posted=source_timestamp_is_recent(posted, now))
        offset += len(items)
        if not items or plan.baseline or offset >= int(payload.get("totalFound") or 0):
            break

    def one(job_id, item):
        detail = fetch_json(f"{api}/{urllib.parse.quote(job_id, safe='')}") or {}
        sections = ((detail.get("jobAd") or {}).get("sections") or {}).values()
        experience = str((detail.get("experienceLevel") or {}).get("label", ""))
        location = detail.get("location") or item.get("location") or {}
        locations = [str(location.get("fullLocation", ""))]
        if str(location.get("country", "")).lower() == "us":
            locations.append("United States")
        job = direct_job(
            board, detail.get("id") or job_id, str(detail.get("name") or item.get("name") or ""),
            locations,
            str(detail.get("applyUrl") or f"https://jobs.smartrecruiters.com/{slug}/{job_id}"),
            " ".join([experience, *[plain_text(str(section.get("text", ""))) for section in sections]]),
            detail.get("releasedDate") or detail.get("releaseDate") or detail.get("createdOn")
            or item.get("releasedDate") or item.get("createdOn"),
        )
        job["company_name"] = str(
            (detail.get("company") or item.get("company") or {}).get("name") or board_company(board)
        )
        return job

    return plan.details(one)


# --- Big-tech career sites ------------------------------------------------------------
# Enabled on 2026-11-27 by the owner's decision (see SOURCE_POLICY.md). These companies
# run their own career sites rather than a shared ATS, so the Simplify harvest never
# found them. Each reader uses what the public careers site itself serves, with no
# login or cookies: Amazon's search JSON, the search pages Google and Apple render on
# the server, Meta's job sitemap and job pages, and the Eightfold search API that
# Qualcomm's site calls. Microsoft's careers API answers 429 to an honest client, so it
# is not read. Like the other readers, a poll lists the newest postings and fetches
# details only for new IDs whose title passes the filter.
BIG_TECH_MAX_PAGES = 3
AMAZON_SEARCH_URL = (
    "https://www.amazon.jobs/en/search.json?category%5B%5D=software-development"
    "&category%5B%5D=machine-learning-science&category%5B%5D=data-science"
    "&normalized_country_code%5B%5D=USA&result_limit=100&sort=recent&offset={offset}"
)
GOOGLE_SEARCH_URL = (
    "https://www.google.com/about/careers/applications/jobs/results/"
    "?location=United%20States&target_level=EARLY&sort_by=date&page={page}"
)
GOOGLE_JOB_URL = "https://www.google.com/about/careers/applications/jobs/results/{id}"
APPLE_SEARCH_URL = "https://jobs.apple.com/en-us/search?sort=newest&location=united-states-USA&page={page}"
APPLE_JOB_URL = "https://jobs.apple.com/en-us/details/{id}/{name}"
META_SITEMAP_URL = "https://www.metacareers.com/jobs/sitemap.xml"
META_JOB_URL = "https://www.metacareers.com/profile/job_details/{id}/"
EIGHTFOLD_PAGE_SIZE = 10
EIGHTFOLD_MAX_PAGES = 5
# Microsoft's site answers 429 to a burst from one network (every request on
# 2026-11-27; on 2026-12-03 the second of two requests a few seconds apart), and reads
# normally a minute later. So it gets one request every 15 s, the newest page of US jobs
# per poll and two job descriptions; descriptions left over are read on the next run.
# Qualcomm's list answered 429 on 106 of 348 polls over 2026-12-01 to 12-03 when its
# pages and details went out back to back, so it is spaced too. Other sites get 2 s.
EIGHTFOLD_SITE_LIMITS = {
    "apply.careers.microsoft.com": {"spacing": 15.0, "pages": 1, "details": 2},
    "careers.qualcomm.com": {"spacing": 10.0, "pages": 2, "details": 4},
}
EIGHTFOLD_DEFAULT_SPACING_SECONDS = 2.0
_eightfold_lock = threading.Lock()
_eightfold_next_slot: dict[str, float] = {}
APPLE_HYDRATION_RE = re.compile(r"window\.__staticRouterHydrationData\s*=\s*JSON\.parse\((\".*?\")\);", re.S)
META_JOB_ID_RE = re.compile(r"/job_details/(\d+)/")
FRACTIONAL_SECONDS_RE = re.compile(r"(\.\d{6})\d+")


def fetch_html(url: str) -> str:
    request = urllib.request.Request(url, headers={
        "User-Agent": "personal-new-grad-job-watcher/1.0",
        "Accept": "text/html,application/xhtml+xml,application/xml",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        return body.decode(response.headers.get_content_charset() or "utf-8", "replace")


def is_fresh(timestamp: int | None, now: int) -> bool:
    return timestamp is None or now - timestamp <= FRESH_DATE_SECONDS


def in_alert_window(timestamp: int | None, now: int) -> bool:
    """Posted within the last day by the source's own date. A date without a time
    counts as midnight UTC, so only a job dated today qualifies."""
    return timestamp is not None and -FUTURE_TIMESTAMP_GRACE_SECONDS <= now - timestamp <= MAX_JOB_AGE_SECONDS


def iso_day(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")


def fetch_amazon_board(board: dict, now: int) -> list[dict]:
    plan = DetailPlan(board)
    for page in range(BIG_TECH_MAX_PAGES):
        payload = fetch_json(AMAZON_SEARCH_URL.format(offset=page * 100))
        items = payload.get("jobs") or []
        days = []
        for item in items:
            try:  # "November 27, 2026"
                day = datetime.strptime(str(item.get("posted_date")), "%B %d, %Y").strftime("%Y-%m-%d")
            except ValueError:
                day = None
            stamp = parse_job_datetime(day)
            days.append(stamp)
            plan.consider(item.get("id_icims") or item.get("id"), item.get("title"),
                          is_fresh(stamp, now), {**item, "_day": day}, just_posted=in_alert_window(stamp, now))
        if plan.baseline or len(items) < 100 or not any(is_fresh(stamp, now) for stamp in days):
            break

    def one(job_id, item):
        locations = [item.get("normalized_location"), item.get("location")]
        if item.get("country_code") == "USA":
            locations.append("United States")
        return with_posting(direct_job(
            board, job_id, str(item.get("title") or ""),
            [str(value) for value in locations if value],
            f'https://www.amazon.jobs{item.get("job_path") or f"/en/jobs/{job_id}"}',
            plain_text("\n".join(str(item.get(key) or "") for key in (
                "description", "basic_qualifications", "preferred_qualifications"
            ))),
            None,
        ), item.get("_day"), now)

    return plan.details(one)


def google_text(value: object) -> str:
    """Google's page data holds rich text as [null, "<html>"] pairs."""
    if isinstance(value, list) and len(value) == 2 and value[0] is None and isinstance(value[1], str):
        return plain_text(value[1])
    return ""


def google_jobs(page_html: str) -> tuple[list, int]:
    start = page_html.find("AF_initDataCallback({key: 'ds:1'")
    data_at = page_html.find("data:", start) if start >= 0 else -1
    if data_at < 0:
        raise ValueError("Google careers page has no job data")
    data, _ = json.JSONDecoder().raw_decode(page_html, data_at + len("data:"))
    jobs = data[0] or []
    total = data[2] if len(data) > 2 and isinstance(data[2], int) else len(jobs)
    return jobs, total


def fetch_google_board(board: dict, now: int) -> list[dict]:
    plan = DetailPlan(board)
    for page in range(1, BIG_TECH_MAX_PAGES + 1):
        jobs, total = google_jobs(fetch_html(GOOGLE_SEARCH_URL.format(page=page)))
        stamps = []
        for item in jobs:
            published = item[13][0] if len(item) > 13 and isinstance(item[13], list) and item[13] else None
            stamp = parse_job_datetime(published)
            stamps.append(stamp)
            plan.consider(item[0], item[1], is_fresh(stamp, now), {"item": item, "published": published},
                          just_posted=in_alert_window(stamp, now))
        if plan.baseline or not jobs or page * len(jobs) >= total or not any(is_fresh(s, now) for s in stamps):
            break

    def one(job_id, payload):
        item = payload["item"]
        locations = [str(entry[0]) for entry in item[9] or [] if isinstance(entry, list) and entry]
        if any(isinstance(entry, list) and entry and entry[-1] == "US" for entry in item[9] or []):
            locations.append("United States")
        description = "\n".join(filter(None, (google_text(value) for value in item)))
        return with_posting(direct_job(
            board, job_id, str(item[1] or ""), locations,
            GOOGLE_JOB_URL.format(id=job_id), description, None,
        ), payload["published"], now)

    return plan.details(one)


def apple_data(page_html: str) -> dict:
    match = APPLE_HYDRATION_RE.search(page_html)
    if not match:
        raise ValueError("Apple jobs page has no hydration data")
    return json.loads(json.loads(match.group(1))).get("loaderData") or {}


def apple_locations(entries: object) -> list[str]:
    locations = []
    for entry in entries or []:
        if isinstance(entry, dict):
            locations.append(", ".join(filter(None, (
                entry.get("city"), entry.get("stateProvince"), entry.get("countryName")
            ))) or str(entry.get("name") or ""))
    return [location for location in locations if location]


def fetch_apple_board(board: dict, now: int) -> list[dict]:
    plan = DetailPlan(board)
    for page in range(1, BIG_TECH_MAX_PAGES + 1):
        results = (apple_data(fetch_html(APPLE_SEARCH_URL.format(page=page))).get("search") or {}).get(
            "searchResults") or []
        stamps = []
        for item in results:
            stamp = parse_job_datetime(FRACTIONAL_SECONDS_RE.sub(r"\1", str(item.get("postDateInGMT") or "")))
            stamps.append(stamp)
            plan.consider(item.get("positionId"), item.get("postingTitle"), is_fresh(stamp, now), item,
                          just_posted=in_alert_window(stamp, now))
        if plan.baseline or len(results) < 20 or not any(is_fresh(s, now) for s in stamps):
            break

    def one(job_id, item):
        url = APPLE_JOB_URL.format(id=job_id, name=item.get("transformedPostingTitle") or "job")
        detail = (apple_data(fetch_html(url)).get("jobDetails") or {}).get("jobsData") or {}
        posted = FRACTIONAL_SECONDS_RE.sub(r"\1", str(detail.get("postDateInGMT") or item.get("postDateInGMT") or ""))
        return with_posting(direct_job(
            board, job_id, str(detail.get("postingTitle") or item.get("postingTitle") or ""),
            apple_locations(detail.get("locations") or item.get("locations")), url,
            plain_text("\n".join(str(detail.get(key) or item.get(key) or "") for key in (
                "jobSummary", "description", "responsibilities",
                "minimumQualifications", "preferredQualifications",
            ))),
            None,
        ), posted or None, now)

    return plan.details(one)


def fetch_meta_board(board: dict, now: int) -> list[dict]:
    """Meta's sitemap lists every open job's page but no titles or dates, so each new
    ID's page is read (its schema.org JobPosting) and the filter runs on that."""
    plan = DetailPlan(board)
    for job_id in dict.fromkeys(META_JOB_ID_RE.findall(fetch_html(META_SITEMAP_URL))):
        plan.consider(job_id, None, True, None, screen_title=False)

    def one(job_id, _):
        url = META_JOB_URL.format(id=job_id)
        page_html = fetch_html(url)
        posting = {}
        for block in LD_JSON_RE.findall(page_html):
            try:
                posting = next(job_postings(json.loads(block)), {}) or posting
            except ValueError:
                continue
        if not posting:
            raise ValueError("Meta job page has no JobPosting data")
        places = posting.get("jobLocation") or []
        places = places if isinstance(places, list) else [places]
        locations = [str(place.get("name") or "") for place in places if isinstance(place, dict)]
        requirements = posting.get("applicantLocationRequirements") or []
        requirements = requirements if isinstance(requirements, list) else [requirements]
        locations += [str(place.get("name") or "") for place in requirements if isinstance(place, dict)]
        return with_posting(direct_job(
            board, job_id, html.unescape(str(posting.get("title") or "")),
            [location for location in locations if location], url,
            plain_text("\n".join(str(posting.get(key) or "") for key in (
                "description", "responsibilities", "qualifications"
            ))),
            None,
        ), posting.get("datePosted"), now)

    return plan.details(one)


def eightfold_fetch(host: str, url: str) -> object:
    """fetch_json, with requests to one site spaced (EIGHTFOLD_SITE_LIMITS)."""
    spacing = EIGHTFOLD_SITE_LIMITS.get(host, {}).get("spacing", EIGHTFOLD_DEFAULT_SPACING_SECONDS)
    if spacing:
        with _eightfold_lock:
            current = time.monotonic()
            start = max(current, _eightfold_next_slot.get(host, 0.0))
            _eightfold_next_slot[host] = start + spacing
        if start > current:
            time.sleep(start - current)
    return fetch_json(url)


def fetch_eightfold_board(board: dict, now: int) -> list[dict]:
    """Eightfold careers sites. The slug is "<careers host>/<domain>". Most sites
    (Qualcomm, Microsoft, Lam Research, Ford, John Deere) serve the PCSX search API and
    need one call per job for its description; a board marked "api": "v2" (Netflix)
    serves the older apply/v2 list, which carries each description."""
    host, domain = str(board["slug"]).split("/", 1)
    limits = EIGHTFOLD_SITE_LIMITS.get(host, {})
    v2 = board.get("api") == "v2"
    api = f"https://{host}/api/pcsx"
    plan = DetailPlan(board)
    for page in range(limits.get("pages", EIGHTFOLD_MAX_PAGES)):
        start = page * EIGHTFOLD_PAGE_SIZE
        if v2:
            payload = eightfold_fetch(host, (
                f"https://{host}/api/apply/v2/jobs?domain={urllib.parse.quote(domain)}"
                f"&start={start}&num={EIGHTFOLD_PAGE_SIZE}&location=United%20States&sort_by=timestamp"
            ))
            positions = payload.get("positions") or []
        else:
            payload = eightfold_fetch(host, (
                f"{api}/search?domain={urllib.parse.quote(domain)}&query=&location=United%20States"
                f"&start={start}&sort_by=timestamp"
            ))
            positions = (payload.get("data") or {}).get("positions") or []
        stamps = []
        for item in positions:
            stamp = parse_job_datetime(item.get("t_create") if v2 else item.get("postedTs") or item.get("creationTs"))
            stamps.append(stamp)
            plan.consider(item.get("id"), item.get("name"), is_fresh(stamp, now), {**item, "_stamp": stamp},
                          just_posted=in_alert_window(stamp, now))
        if (plan.baseline or len(positions) < EIGHTFOLD_PAGE_SIZE
                or not any(is_fresh(stamp, now) for stamp in stamps)):
            break

    def one(job_id, item):
        stamp = item.get("_stamp")
        if v2:
            locations = [str(value) for value in item.get("locations") or [item.get("location")] if value]
            if any(value.endswith("United States of America") for value in locations):
                locations.append("United States")
            return with_posting(direct_job(
                board, job_id, str(item.get("name") or ""), locations,
                str(item.get("canonicalPositionUrl") or f"https://{host}/careers/job/{job_id}"),
                plain_text(str(item.get("job_description") or "")),
                None,
            ), iso_day(stamp) if stamp else None, now)
        detail = eightfold_fetch(host, (
            f"{api}/position_details?position_id={urllib.parse.quote(job_id)}"
            f"&domain={urllib.parse.quote(domain)}&hl=en"
        )).get("data") or {}
        locations = [str(value) for value in detail.get("locations") or item.get("locations") or []]
        if any(str(value).endswith((", US", "United States of America")) for value in
               (detail.get("standardizedLocations") or []) + locations):
            locations.append("United States")
        return with_posting(direct_job(
            board, job_id, str(detail.get("name") or item.get("name") or ""), locations,
            str(detail.get("publicUrl") or f"https://{host}{item.get('positionUrl') or ''}"),
            plain_text(str(detail.get("jobDescription") or "")),
            None,
        ), iso_day(stamp) if stamp else None, now)

    return plan.details(one, limits.get("details"))


# --- Jibe careers sites ------------------------------------------------------------
# Enabled on 2026-12-03 by the owner's decision (see SOURCE_POLICY.md). AMD, Rivian,
# GitHub, Garmin, DocuSign and Costco keep their jobs in iCIMS but show them on a Jibe careers
# site, whose iCIMS portal lists nothing. The site's own search API lists US jobs
# newest first with the full description, so a poll is one request.
JIBE_PAGE_SIZE = 100


def fetch_jibe_board(board: dict, now: int) -> list[dict]:
    """A Jibe careers site. The slug is the site's host (careers.amd.com)."""
    host = str(board["slug"])
    payload = fetch_json(
        f"https://{host}/api/jobs?page=1&limit={JIBE_PAGE_SIZE}&sortBy=posted_date"
        "&descending=true&location=United%20States", board=board,
    )
    jobs = []
    for entry in payload.get("jobs") or []:
        item = entry.get("data") or {}
        posted = item.get("posted_date") or item.get("create_date")
        if not source_timestamp_is_recent(posted, now):
            continue
        locations = [item.get("full_location"), item.get("location_name")]
        if item.get("country_code") == "US":
            locations.append("United States")
        job_id = str(item.get("req_id") or item.get("slug") or "")
        jobs.append(direct_job(
            board, job_id, str(item.get("title") or ""), [str(value) for value in locations if value],
            f"https://{host}/jobs/{item.get('slug') or job_id}",
            "\n".join(plain_text(str(item.get(key) or ""))
                      for key in ("description", "responsibilities", "qualifications")).strip(),
            posted,
        ))
    return jobs


# --- Ashby job pages ---------------------------------------------------------------
# Enabled on 2026-12-03 by the owner's decision (see SOURCE_POLICY.md). Some companies
# turn Ashby's public posting API off (it answers 404) while their jobs.ashbyhq.com page
# still lists every job in the page's own data: Whatnot, EvenUp, Augment, Chainlink
# Labs, Cherry. For those the board page gives job IDs and titles, and each new job's
# page its description and schema.org posting date.
ASHBY_PAGE_URL = "https://jobs.ashbyhq.com/{slug}"
ASHBY_APP_DATA_RE = re.compile(r"window\.__appData\s*=\s*")


def ashby_app_data(page_html: str) -> dict:
    match = ASHBY_APP_DATA_RE.search(page_html)
    if not match:
        return {}
    data, _ = json.JSONDecoder().raw_decode(page_html, match.end())
    return data if isinstance(data, dict) else {}


def fetch_ashby_page_board(board: dict, now: int, api_error: urllib.error.HTTPError) -> list[dict]:
    """An Ashby board whose posting API is off. A board with no page either keeps the
    API's 404, so the missing-board handling (migration probe, failure count) runs."""
    slug = quoted_slug(board)
    try:
        data = ashby_app_data(fetch_html(ASHBY_PAGE_URL.format(slug=slug)))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise api_error from None
        raise
    if not isinstance(data.get("jobBoard"), dict):
        raise api_error
    plan = DetailPlan(board)
    for posting in data["jobBoard"].get("jobPostings") or []:
        # The list carries no dates: every new ID gets its page read (the job's own
        # date decides whether it is recent), also on a board's first poll.
        plan.consider(posting.get("id"), posting.get("title"), True, posting, just_posted=True)

    def one(job_id, posting):
        url = f"{ASHBY_PAGE_URL.format(slug=slug)}/{urllib.parse.quote(job_id)}"
        page = fetch_html(url)
        detail = ashby_app_data(page).get("posting") or {}
        if detail.get("isListed") is False:
            return None
        listing = posting_page_text(page) if not detail.get("descriptionHtml") else ""
        locations = [str(detail.get("locationName") or posting.get("locationName") or "")]
        locations += [str(value) for value in detail.get("secondaryLocationNames") or []]
        locations += posting_locations(ld := ld_job_posting(page))
        return with_posting(direct_job(
            board, job_id, str(detail.get("title") or posting.get("title") or ""),
            [location for location in locations if location], url,
            plain_text(str(detail.get("descriptionHtml") or "")) or listing,
            None,
        ), ld.get("datePosted"), now)

    return plan.details(one)


# --- Gem job boards -----------------------------------------------------------------
# Enabled on 2026-12-03 by the owner's decision (see SOURCE_POLICY.md). Groq, Retool,
# Bilt and other startups post on Gem's ATS (jobs.gem.com/<board>). Gem publishes a
# Job Board API shaped like Greenhouse's whose list carries each description, so a
# poll is one request.
GEM_JOBS_URL = "https://api.gem.com/job_board/v0/{slug}/job_posts/"


def fetch_gem_board(board: dict, now: int) -> list[dict]:
    """A Gem job board. The slug is the board's name in its jobs.gem.com link."""
    payload = fetch_json(GEM_JOBS_URL.format(slug=quoted_slug(board)), board=board)
    jobs = []
    for item in payload if isinstance(payload, list) else []:
        posted = item.get("first_published_at") or item.get("created_at")
        if not source_timestamp_is_recent(posted, now):
            continue
        locations = [str((item.get("location") or {}).get("name") or "")]
        locations += [str((office.get("location") or {}).get("name") or office.get("name") or "")
                      for office in item.get("offices") or [] if isinstance(office, dict)]
        if item.get("location_type") == "remote" and not any(locations):
            locations.append("Remote")
        jobs.append(direct_job(
            board, item.get("id"), str(item.get("title") or ""), locations,
            str(item.get("absolute_url") or f'https://jobs.gem.com/{board["slug"]}/{item.get("id")}'),
            str(item.get("content_plain") or "") or plain_text(str(item.get("content") or "")),
            posted,
        ))
    return jobs


# --- Y Combinator company job pages ------------------------------------------------
# Enabled on 2026-12-03 by the owner's decision (see SOURCE_POLICY.md). Hundreds of small
# YC startups (most with ten people or fewer) post only on YC's Work at a Startup, where
# few people apply. Each company's public jobs page (ycombinator.com/companies/<slug>/jobs,
# which robots.txt allows) lists its jobs; a new job's own page carries the description,
# YC's minimum-experience and visa fields, and a schema.org JobPosting with its time.
YC_COMPANY_JOBS_URL = "https://www.ycombinator.com/companies/{slug}/jobs"
YC_PAGE_DATA_RE = re.compile(r'data-page="([^"]+)"')
YC_AGE_RE = re.compile(r"(\d+|an?|less than a)\s*(minute|hour|day|week|month|year)", re.I)
YC_AGE_DAYS = {"minute": 1 / 1440, "hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 365}
# YC's visa field. "US citizen/visa only" means the company hires only people already
# allowed to work in the US, which is what the no-sponsorship rule is for.
YC_VISA_TEXT = {
    "US citizen/visa only": "Visa sponsorship is not available.",
    "Will sponsor": "We sponsor visas.",
}


def yc_page_data(page_html: str) -> dict:
    match = YC_PAGE_DATA_RE.search(page_html)
    if not match:
        raise ValueError("YC page has no page data")
    return (json.loads(html.unescape(match.group(1))) or {}).get("props") or {}


def yc_age_days(text: object) -> float | None:
    """ "about 3 hours" -> 0.125, "1 day" -> 1, "over 1 year" -> 365."""
    match = YC_AGE_RE.search(str(text or ""))
    if not match:
        return None
    count = match.group(1).lower()
    number = 0 if count.startswith("less") else 1 if count in ("a", "an") else int(count)
    return number * YC_AGE_DAYS[match.group(2).lower()]


def yc_requirements(job: dict) -> str:
    """YC's structured fields, phrased so the experience and sponsorship rules read them."""
    lines = []
    experience = str(job.get("minExperience") or "")
    years = re.match(r"(\d+)\+? years?", experience)
    if years:
        lines.append(f"Minimum experience required: {years.group(1)}+ years.")
    elif "new grad" in experience.lower():
        lines.append("New grads are welcome.")
    if YC_VISA_TEXT.get(str(job.get("visa") or "")):
        lines.append(YC_VISA_TEXT[str(job.get("visa"))])
    return "\n".join(lines)


def fetch_yc_board(board: dict, now: int) -> list[dict]:
    """A YC company's jobs. The slug is the company's ycombinator.com slug."""
    props = yc_page_data(fetch_html(YC_COMPANY_JOBS_URL.format(slug=urllib.parse.quote(str(board["slug"])))))
    plan = DetailPlan(board)
    for job in props.get("jobPostings") or []:
        age = yc_age_days(job.get("createdAt"))
        plan.consider(job.get("id"), job.get("title"), age is not None and age <= 2, job,
                      just_posted=age is not None and age < 1)

    def one(job_id, job):
        page = fetch_html("https://www.ycombinator.com" + str(job.get("url") or ""))
        detail = yc_page_data(page).get("job") or job
        posting = ld_job_posting(page)
        locations = [part.strip() for part in str(detail.get("location") or job.get("location") or "").split(" / ")]
        country = (posting.get("applicantLocationRequirements") or {})
        if isinstance(country, dict) and str(country.get("name") or "").upper() in ("US", "USA"):
            locations.append("United States")
        job_out = with_posting(direct_job(
            board, job_id, str(detail.get("title") or job.get("title") or "").strip(),
            [location for location in locations if location],
            "https://www.ycombinator.com" + str(job.get("url") or ""),
            "\n".join(filter(None, [plain_text(str(detail.get("description") or "")), yc_requirements(detail)])),
            None,
        ), posting.get("datePosted"), now)
        if job.get("companyName") and not board.get("company"):
            job_out["company_name"] = str(job["companyName"])
        return job_out

    return plan.details(one)


# --- iCIMS and UKG -------------------------------------------------------------------
# Enabled on 2026-11-28 by the owner's decision (see SOURCE_POLICY.md). About a third
# of Simplify's new-grad roles sit on systems with no reader, iCIMS and UKG among the
# largest. iCIMS has no public JSON, so its careers portal's search page is read for
# job IDs and titles, and the job page (which embeds a schema.org JobPosting for search
# engines) for each new ID whose title passes. A UKG (UltiPro) job board loads its
# list from a JSON endpoint, newest first, and embeds each job's details in its page.
# Avature was looked at too, but its lists are alphabetical with a few jobs a page and
# its feed shows the oldest jobs, so seeing a new job would mean paging through all of
# them on every poll; it is left to the Simplify backstop.
ICIMS_MAX_PAGES = 2
ICIMS_ANCHOR_RE = re.compile(r"<a\b[^>]*\bhref=\"(https?://[^\"]+/jobs/(\d+)/[^\"]*)\"[^>]*>(.*?)</a>", re.S | re.I)
ICIMS_TITLE_ATTR_RE = re.compile(r"\btitle=\"\d+ - ([^\"]+)\"")
UKG_PAGE_SIZE = 50
UKG_MAX_PAGES = 3
UKG_DETAIL_RE = re.compile(r"CandidateOpportunityDetail\(")


def icims_listing(page_html: str) -> list[tuple[str, str]]:
    """(job ID, title) for each job card on an iCIMS search page, in page order."""
    found: dict[str, str] = {}
    for match in ICIMS_ANCHOR_RE.finditer(page_html):
        href, job_id, inner = match.groups()
        attr = ICIMS_TITLE_ATTR_RE.search(match.group(0))
        title = html.unescape(attr.group(1)) if attr else plain_text(inner)
        if not title:
            slug = href.split(f"/jobs/{job_id}/", 1)[1].split("/", 1)[0]
            title = "" if slug == "job" else slug.replace("-", " ")
        if title and job_id not in found:
            found[job_id] = title.strip()
    return list(found.items())


def ld_job_posting(page_html: str) -> dict:
    for block in LD_JSON_RE.findall(page_html):
        try:
            posting = next(job_postings(json.loads(block)), None)
        except ValueError:
            continue
        if posting:
            return posting
    return {}


def posting_locations(posting: dict) -> list[str]:
    places = posting.get("jobLocation") or []
    places = places if isinstance(places, list) else [places]
    locations = []
    for place in places:
        address = (place.get("address") or {}) if isinstance(place, dict) else {}
        if isinstance(address, dict):
            country = str(address.get("addressCountry") or "")
            if isinstance(address.get("addressCountry"), dict):
                country = str(address["addressCountry"].get("name") or "")
            locations.append(", ".join(filter(None, (
                str(address.get("addressLocality") or ""), str(address.get("addressRegion") or ""),
                "United States" if country.upper() in ("US", "USA") else country,
            ))))
    return [location for location in locations if location]


def fetch_icims_board(board: dict, now: int) -> list[dict]:
    host = str(board["slug"])
    plan = DetailPlan(board)
    for page in range(ICIMS_MAX_PAGES):
        listing = icims_listing(fetch_html(f"https://{host}/jobs/search?ss=1&in_iframe=1&pr={page}"))
        for job_id, title in listing:
            plan.consider(job_id, title, True, title)
        # A second page only when every job on the first one is new (a burst of postings).
        if plan.baseline or not listing or any(job_id in plan.known for job_id, _ in listing):
            break

    def one(job_id, title):
        url = f"https://{host}/jobs/{job_id}/job"
        page_html = fetch_html(f"{url}?in_iframe=1")
        posting = ld_job_posting(page_html)
        description = plain_text(html.unescape(str(posting.get("description") or ""))) if posting else \
            posting_page_text(page_html)
        return with_posting(direct_job(
            board, job_id, html.unescape(str(posting.get("title") or title)),
            posting_locations(posting), url, description, None,
        ), posting.get("datePosted"), now)

    return plan.details(one)


def ukg_locations(entries: object, remote: bool) -> list[str]:
    locations = []
    for entry in entries or []:
        address = (entry or {}).get("Address") or {}
        country = (address.get("Country") or {}).get("Name") or (address.get("Country") or {}).get("Code") or ""
        locations.append(", ".join(filter(None, (
            address.get("City"), (address.get("State") or {}).get("Code"),
            "United States" if str(country).upper() in ("USA", "US", "UNITED STATES") else country,
        ))) or str((entry or {}).get("LocalizedDescription") or ""))
    if remote:
        locations.append("Remote")
    return [str(location) for location in locations if location]


def fetch_ukg_board(board: dict, now: int) -> list[dict]:
    """A UKG (UltiPro) job board. The slug is "<host>/<tenant>/<job board ID>"."""
    host, tenant, board_id = str(board["slug"]).split("/", 2)
    base = f"https://{host}/{tenant}/JobBoard/{board_id}"
    plan = DetailPlan(board)
    for page in range(UKG_MAX_PAGES):
        payload = fetch_json(f"{base}/JobBoardView/LoadSearchResults", json.dumps({
            "opportunitySearch": {
                "Top": UKG_PAGE_SIZE, "Skip": page * UKG_PAGE_SIZE, "QueryString": "",
                "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}],
                "Filters": [{"t": "TermsSearchFilterDto", "fieldName": field, "extra": None, "values": []}
                            for field in (4, 5, 6)],
            },
            "matchCriteria": {"PreferredJobs": [], "Educations": [], "LicenseAndCertifications": [],
                              "Skills": [], "hasNoLicenses": False, "SkippedSkills": []},
        }).encode())
        items = payload.get("opportunities") or []
        stamps = []
        for item in items:
            stamp = parse_job_datetime(FRACTIONAL_SECONDS_RE.sub(r"\1", str(item.get("PostedDate") or "")))
            stamps.append(stamp)
            plan.consider(item.get("Id"), item.get("Title"), is_fresh(stamp, now), item,
                          just_posted=in_alert_window(stamp, now))
        if plan.baseline or len(items) < UKG_PAGE_SIZE or not any(is_fresh(stamp, now) for stamp in stamps):
            break

    def one(job_id, item):
        url = f"{base}/OpportunityDetail?opportunityId={urllib.parse.quote(job_id)}"
        page_html = fetch_html(url)
        match = UKG_DETAIL_RE.search(page_html)
        detail = {}
        if match:
            detail, _ = json.JSONDecoder().raw_decode(page_html, page_html.index("{", match.end() - 1))
        posted = FRACTIONAL_SECONDS_RE.sub(r"\1", str(detail.get("PostedDate") or item.get("PostedDate") or ""))
        remote = str(detail.get("JobLocationType") or item.get("JobLocationType")) == "2"
        return with_posting(direct_job(
            board, job_id, str(detail.get("Title") or item.get("Title") or ""),
            ukg_locations(detail.get("Locations") or item.get("Locations"), remote), url,
            plain_text(str(detail.get("Description") or item.get("BriefDescription") or "")),
            None,
        ), posted or None, now)

    return plan.details(one)


CAREER_SITE_FETCHERS = {
    "icims": fetch_icims_board,
    "ukg": fetch_ukg_board,
    "amazon": fetch_amazon_board,
    "google": fetch_google_board,
    "apple": fetch_apple_board,
    "meta": fetch_meta_board,
    "eightfold": fetch_eightfold_board,
    "jibe": fetch_jibe_board,
    "gem": fetch_gem_board,
    "yc": fetch_yc_board,
    "greenhouse": fetch_greenhouse_board,
    "smartrecruiters": fetch_smartrecruiters_board,
    "workday": fetch_workday_board,
    "oracle": fetch_oracle_board,
    "bamboohr": fetch_bamboohr_board,
    "rippling": fetch_rippling_board,
    "jobvite": fetch_jobvite_board,
    "jazzhr": fetch_jazzhr_board,
}


def prepare_boards(connection: sqlite3.Connection, boards: list[dict]) -> list[dict]:
    """Attach ETags, and known job IDs plus baseline status for DetailPlan readers."""
    initialized = {row[0] for row in connection.execute("SELECT board_key FROM initialized_boards")}
    etags = dict(connection.execute("SELECT board_key, etag FROM board_etags"))
    prepared = []
    for board in boards:
        key = f'{board["provider"]}:{board["slug"]}'
        extra = {"_etag": etags.get(key)} if etags.get(key) and key in initialized else {}
        if board.get("provider") in DETAIL_PROVIDERS:
            extra["_known_ids"] = frozenset(row[0] for row in connection.execute(
                "SELECT job_id FROM observed_source_jobs WHERE source = ?", (key,)
            ))
            extra["_baseline"] = key not in initialized
        prepared.append({**board, **extra} if extra else board)
    return prepared


def record_board_checked(connection: sqlite3.Connection, board: dict, checked_at: int) -> None:
    """A 304: the board answered and nothing changed, so keep its counts."""
    connection.execute(
        "INSERT INTO board_stats(board_key, last_checked) VALUES (?, ?) "
        "ON CONFLICT(board_key) DO UPDATE SET last_checked=excluded.last_checked, failure_count=0",
        (f'{board["provider"]}:{board["slug"]}', checked_at),
    )


def remember_etag(connection: sqlite3.Connection, board: dict) -> None:
    if board.get("_new_etag"):
        connection.execute(
            "INSERT INTO board_etags(board_key, etag) VALUES (?, ?) "
            "ON CONFLICT(board_key) DO UPDATE SET etag=excluded.etag",
            (f'{board["provider"]}:{board["slug"]}', board["_new_etag"]),
        )


def remember_listed_ids(connection: sqlite3.Connection, board: dict) -> None:
    ids = board.get("_listed_ids")
    if ids:
        key = f'{board["provider"]}:{board["slug"]}'
        connection.executemany(
            "INSERT OR IGNORE INTO observed_source_jobs(source, job_id) VALUES (?, ?)",
            [(key, job_id) for job_id in ids],
        )


# --- Board discovery ------------------------------------------------------------------
# SimplifyJobs publishes its curated new-grad and internship lists as JSON. Every apply
# link names a company's ATS board, so the lists double as a directory of companies
# that hire new grads. New boards are added to state/ats_boards.json once a day, and
# fresh new-grad listings are also used as a backstop source for roles on ATSes the
# watcher can't read (SuccessFactors, Avature, custom career sites).

SIMPLIFY_LISTINGS = {
    "simplify-newgrad": "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json",
    "simplify-interns": "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
}
SIMPLIFY_INTERVALS = {"simplify-newgrad": 15 * 60, "simplify-interns": 24 * 60 * 60}
HARVEST_CATEGORIES = {
    "Software", "AI/ML/Data", "Software Engineering", "Data Science, AI & Machine Learning",
}
HARVEST_MAX_AGE_SECONDS = 365 * 24 * 60 * 60
LOCALE_SEGMENT_RE = re.compile(r"^[a-z]{2}(?:-[A-Za-z]{2})?$")
SIMPLIFY_CITIZENSHIP = "U.S. Citizenship is Required"
SIMPLIFY_SPONSORSHIP_TEXT = {
    SIMPLIFY_CITIZENSHIP: "U.S. citizenship is required.",
    "Does Not Offer Sponsorship": "Visa sponsorship is not available.",
}


# The big-tech career sites each have one board (see "Big-tech career sites").
BIG_TECH_HOSTS = {
    "www.amazon.jobs": {"provider": "amazon", "slug": "amazon", "company": "Amazon"},
    "amazon.jobs": {"provider": "amazon", "slug": "amazon", "company": "Amazon"},
    "www.google.com": {"provider": "google", "slug": "google", "company": "Google"},
    "jobs.apple.com": {"provider": "apple", "slug": "apple", "company": "Apple"},
    "www.metacareers.com": {"provider": "meta", "slug": "meta", "company": "Meta"},
    "metacareers.com": {"provider": "meta", "slug": "meta", "company": "Meta"},
    "careers.qualcomm.com": {"provider": "eightfold", "slug": "careers.qualcomm.com/qualcomm.com",
                             "company": "Qualcomm"},
    "apply.careers.microsoft.com": {"provider": "eightfold", "slug": "apply.careers.microsoft.com/microsoft.com",
                                    "company": "Microsoft"},
    "jobs.careers.microsoft.com": {"provider": "eightfold", "slug": "apply.careers.microsoft.com/microsoft.com",
                                   "company": "Microsoft"},
    "explore.jobs.netflix.net": {"provider": "eightfold", "slug": "explore.jobs.netflix.net/netflix.com",
                                 "company": "Netflix", "api": "v2"},
    "careers.lamresearch.com": {"provider": "eightfold", "slug": "careers.lamresearch.com/lamresearch.com",
                                "company": "Lam Research"},
    "jobs.ford.com": {"provider": "eightfold", "slug": "jobs.ford.com/ford.com", "company": "Ford"},
    "careers.deere.com": {"provider": "eightfold", "slug": "careers.deere.com/johndeere.com",
                          "company": "John Deere"},
    "careers.amd.com": {"provider": "jibe", "slug": "careers.amd.com", "company": "AMD"},
    "careers.rivian.com": {"provider": "jibe", "slug": "careers.rivian.com", "company": "Rivian"},
    "www.github.careers": {"provider": "jibe", "slug": "www.github.careers", "company": "GitHub"},
    "careers.garmin.com": {"provider": "jibe", "slug": "careers.garmin.com", "company": "Garmin"},
    "careers.docusign.com": {"provider": "jibe", "slug": "careers.docusign.com", "company": "DocuSign"},
    "careers.costco.com": {"provider": "jibe", "slug": "careers.costco.com", "company": "Costco"},
}


def board_from_url(url: str, company: str = "") -> dict | None:
    parts = urllib.parse.urlsplit(str(url or ""))
    host = parts.netloc.lower().split(":")[0]
    path = [segment for segment in parts.path.split("/") if segment]
    query = urllib.parse.parse_qs(parts.query)
    board = None
    if host.endswith("greenhouse.io"):
        slug = (query.get("for") or [None])[0] if path[:1] == ["embed"] else (path[0] if path else None)
        board = slug and {"provider": "greenhouse", "slug": slug.lower()}
    elif host in {"jobs.lever.co", "jobs.eu.lever.co"} and path:
        board = {"provider": "lever-eu" if ".eu." in host else "lever", "slug": path[0].lower()}
    elif host == "jobs.ashbyhq.com" and path:
        # Ashby board names keep their case and spaces ("Hippocratic AI"); links
        # carry them percent-encoded, and the readers encode the name themselves.
        board = {"provider": "ashby", "slug": urllib.parse.unquote(path[0])}
    elif host in {"jobs.smartrecruiters.com", "careers.smartrecruiters.com"} and path:
        board = {"provider": "smartrecruiters", "slug": path[0]}
    elif host == "apply.workable.com" and path and path[0] != "j":
        board = {"provider": "workable", "slug": path[0].lower()}
    elif host.endswith(".myworkdayjobs.com"):
        segments = [segment for segment in path if not LOCALE_SEGMENT_RE.match(segment)]
        if segments and segments[0] != "wday":
            board = {"provider": "workday", "slug": f"{host}/{host.split('.')[0]}/{segments[0]}"}
    elif host.endswith(".myworkdaysite.com") and "recruiting" in path:
        index = path.index("recruiting")
        if len(path) > index + 2:
            board = {"provider": "workday", "slug": f"{host}/{path[index + 1]}/{path[index + 2]}"}
    elif host.endswith("oraclecloud.com") and "sites" in path:
        index = path.index("sites")
        if len(path) > index + 1:
            board = {"provider": "oracle", "slug": f"{host}/{path[index + 1]}"}
    elif host.endswith(".bamboohr.com") and host.count(".") == 2:
        board = {"provider": "bamboohr", "slug": host.split(".")[0]}
    elif host.endswith(".applytojob.com"):
        board = {"provider": "jazzhr", "slug": host.split(".")[0]}
    elif host in {"www.ycombinator.com", "ycombinator.com"} and path[:1] == ["companies"] and len(path) > 1 \
            and not path[1].startswith(("?", "industry", "location", "batch", "tags")):
        board = {"provider": "yc", "slug": path[1].lower()}
    elif host == "jobs.gem.com" and path:
        board = {"provider": "gem", "slug": path[0]}
    elif host == "jobs.jobvite.com" and path:
        board = {"provider": "jobvite", "slug": path[0].lower()}
    elif host == "ats.rippling.com" and path:
        segments = [segment for segment in path if not LOCALE_SEGMENT_RE.match(segment)]
        board = segments and {"provider": "rippling", "slug": segments[0]}
    elif host.endswith(".recruitee.com"):
        board = {"provider": "recruitee", "slug": host.split(".")[0]}
    elif host.endswith(".icims.com") and host.count(".") == 2 and path[:1] == ["jobs"]:
        board = {"provider": "icims", "slug": host}
    elif (host in {"recruiting.ultipro.com", "recruiting2.ultipro.com"} or host.endswith(".rec.pro.ukg.net")) \
            and len(path) >= 3 and path[1].lower() == "jobboard":
        board = {"provider": "ukg", "slug": f"{host}/{path[0]}/{path[2].lower()}"}
    elif host in BIG_TECH_HOSTS and (host != "www.google.com" or path[:2] == ["about", "careers"]):
        board = dict(BIG_TECH_HOSTS[host])
    if not board:
        return None
    if company and not board.get("company"):
        board["company"] = company
    return board


def registry_key(board: dict) -> str:
    return f'{board.get("provider")}:{str(board.get("slug", "")).lower()}'


def write_registry(boards: list[dict], registry_path: Path) -> None:
    temporary = registry_path.with_name(f".{registry_path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(boards, indent=2) + "\n")
    os.replace(temporary, registry_path)


# Boards never to add back or migrate: slugs that belong to a different company
# elsewhere. Extend in state/board_denylist.json (a JSON list of provider:slug keys).
DEFAULT_BOARD_DENYLIST = ("greenhouse:alma", "ashby:alma")
BOARD_DENYLIST_PATH = STATE_DIR / "board_denylist.json"


def load_board_denylist() -> set[str]:
    keys = list(DEFAULT_BOARD_DENYLIST)
    try:
        if BOARD_DENYLIST_PATH.exists():
            keys += json.loads(BOARD_DENYLIST_PATH.read_text())
    except (OSError, ValueError) as exc:
        print(f"job-watcher: ignoring unreadable {BOARD_DENYLIST_PATH}: {exc}", file=sys.stderr)
    return {str(key).lower() for key in keys}


def harvest_boards(listings: list[dict], known_keys: set[str], now: int) -> list[dict]:
    found = []
    known_keys |= load_board_denylist()
    for listing in listings:
        if listing.get("category") not in HARVEST_CATEGORIES:
            continue
        if now - int(listing.get("date_posted") or 0) > HARVEST_MAX_AGE_SECONDS:
            continue
        company = str(listing.get("company_name") or "").strip()
        if normalize_company(company) in EXCLUDED_COMPANIES:
            continue
        board = board_from_url(listing.get("url", ""), company)
        if not board or board["provider"] not in SUPPORTED_PROVIDERS:
            continue
        key = registry_key(board)
        if key not in known_keys:
            known_keys.add(key)
            found.append({**board, "source": "simplify"})
    return found


def simplify_jobs(listings: list[dict], now: int) -> list[dict]:
    jobs = []
    for listing in listings:
        posted = int(listing.get("date_posted") or 0)
        if listing.get("category") not in HARVEST_CATEGORIES or now - posted > MAX_JOB_AGE_SECONDS:
            continue
        jobs.append({
            "source": "simplify",
            "id": f'simplify:{listing.get("id")}',
            "title": str(listing.get("title") or ""),
            "company_name": str(listing.get("company_name") or ""),
            "locations": [str(value) for value in listing.get("locations") or []],
            "url": str(listing.get("url") or ""),
            "description": SIMPLIFY_SPONSORSHIP_TEXT.get(str(listing.get("sponsorship") or ""), ""),
            "posted_at": posted,
            "posted_precision": "listed",
            "active": bool(listing.get("active", True)),
            "is_visible": bool(listing.get("is_visible", True)),
        })
    return jobs


SIMPLIFY_DUPLICATE_MARGIN_SECONDS = 24 * 60 * 60


def without_direct_duplicates(connection: sqlite3.Connection, jobs: list[dict]) -> list[dict]:
    """Drop Simplify copies of jobs on boards the watcher already reads in full.

    A Simplify listing has no description, so a copy of a posting that the direct
    reader rejected (5+ years, no sponsorship, clearance) would otherwise be mailed.
    A copy is dropped only when its board was baselined well before the listing
    (so the direct reader saw the job as new) and the board is reading cleanly.
    """
    baselined = {
        key.lower(): int(stamp or 0) for key, stamp in connection.execute(
            "SELECT board_key, strftime('%s', initialized_at) FROM initialized_boards"
        )
    }
    failing = {
        key.lower() for (key,) in connection.execute(
            "SELECT board_key FROM board_stats WHERE failure_count > 0"
        )
    }
    kept = []
    for job in jobs:
        board = board_from_url(job.get("url", ""))
        key = registry_key(board) if board else ""
        since = baselined.get(key)
        if (since is not None and key not in failing
                and since < int(job.get("posted_at") or 0) - SIMPLIFY_DUPLICATE_MARGIN_SECONDS):
            continue
        kept.append(job)
    return kept


# --- Posting pages for Simplify backstop jobs --------------------------------------
# Enabled on 2026-11-25 by the owner's decision (see SOURCE_POLICY.md). A Simplify
# listing carries no description, so a new backstop job that passes every other
# filter has its public posting page read once, with no login, cookies or scripts,
# and the experience, clearance and sponsorship rules run on that text. Most career
# sites (iCIMS, Workday, Jibe, Lever, Ashby) embed a schema.org JobPosting, which is
# the clean description; otherwise the page's visible text is used, cut off where
# the application form starts. A page that cannot be read leaves the job as it was.
SIMPLIFY_PAGE_READS_PER_RUN = 12
PAGE_READ_WORKERS = 4
PAGE_READ_TIMEOUT_SECONDS = 10
PAGE_READ_MAX_BYTES = 3_000_000
LD_JSON_RE = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)
HIDDEN_BLOCK_RE = re.compile(r"<(script|style|noscript|template|svg)\b.*?</\1\s*>", re.S | re.I)
APPLICATION_FORM_RE = re.compile(
    r"\b(?:apply for this (?:job|position|role)|submit (?:your )?application|first name\s*\*|"
    r"resume/cv|attach resume|upload (?:your )?resume|paste your resume|"
    r"voluntary self-identification)\b",
    re.I,
)


def job_postings(data: object):
    """Every schema.org JobPosting in a parsed JSON-LD block."""
    if isinstance(data, list):
        for item in data:
            yield from job_postings(item)
    elif isinstance(data, dict):
        kind = data.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            yield data
        for item in data.get("@graph") or []:
            yield from job_postings(item)


def posting_page_text(page: str) -> str:
    for block in LD_JSON_RE.findall(page):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for posting in job_postings(data):
            parts = [str(posting.get(key) or "") for key in ("description", "qualifications")]
            experience = posting.get("experienceRequirements")
            if isinstance(experience, dict) and experience.get("monthsOfExperience"):
                months = int(float(experience["monthsOfExperience"]))
                parts.append(f"Minimum of {months // 12} years of experience required.")
            elif isinstance(experience, str):
                parts.append(experience)
            text = plain_text("\n".join(part for part in parts if part))
            if text:
                return text
    body = re.search(r"<body\b.*", page, re.S | re.I)
    text = plain_text(HIDDEN_BLOCK_RE.sub(" ", body.group(0) if body else page))
    form = APPLICATION_FORM_RE.search(text)
    return text[: form.start()] if form and form.start() > 500 else text


def ats_detail_text(url: str) -> str | None:
    """The description from the public detail endpoint the watcher's own reader uses,
    for posting pages that render only with JavaScript. None for other systems."""
    board = board_from_url(url)
    provider = (board or {}).get("provider")
    path = [segment for segment in urllib.parse.urlsplit(url).path.split("/") if segment]
    if provider == "workday" and "job" in path:
        host, tenant, site = str(board["slug"]).split("/", 2)
        rest = "/".join(path[path.index("job"):])
        info = (workday_fetch(f"https://{host}/wday/cxs/{tenant}/{site}/{rest}") or {}).get(
            "jobPostingInfo") or {}
        return plain_text(str(info.get("jobDescription") or ""))
    if provider == "oracle" and "job" in path and len(path) > path.index("job") + 1:
        host, site = str(board["slug"]).split("/", 1)
        job_id = urllib.parse.quote(path[path.index("job") + 1])
        detail = (fetch_json(
            f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
            f"?expand=all&onlyData=true&finder=ById;Id=%22{job_id}%22,siteNumber={site}"
        ).get("items") or [{}])[0]
        return "\n".join(plain_text(str(detail.get(key) or "")) for key in (
            "ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr",
        )).strip()
    if provider == "bamboohr" and any(segment.isdigit() for segment in path):
        job_id = next(segment for segment in path if segment.isdigit())
        opening = (fetch_json(f'https://{board["slug"]}.bamboohr.com/careers/{job_id}/detail')
                   .get("result") or {}).get("jobOpening") or {}
        return "\n".join(filter(None, [
            str(opening.get("minimumExperience") or ""), plain_text(str(opening.get("description") or "")),
        ]))
    if provider == "workable" and "j" in path and len(path) > path.index("j") + 1:
        code = urllib.parse.quote(path[path.index("j") + 1])
        detail = fetch_json(f'https://apply.workable.com/api/v2/accounts/{board["slug"]}/jobs/{code}') or {}
        return "\n".join(plain_text(str(detail.get(key) or "")) for key in ("description", "requirements")).strip()
    return None


def fetch_posting_page(url: str) -> str:
    detail = ats_detail_text(url)
    if detail is not None:
        return detail
    request = urllib.request.Request(url, headers={
        "User-Agent": "personal-new-grad-job-watcher/1.0",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(request, timeout=PAGE_READ_TIMEOUT_SECONDS) as response:
        body = response.read(PAGE_READ_MAX_BYTES)
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        charset = response.headers.get_content_charset() or "utf-8"
    return posting_page_text(body.decode(charset, "replace"))


def with_page_descriptions(connection: sqlite3.Connection, jobs: list[dict]) -> list[dict]:
    """Fill in the description of new backstop jobs that would otherwise be mailed."""
    pending = [
        job for job in jobs
        if not job.get("description") and job.get("url") and matches(job)
        and not job_seen(connection, job)
    ][:SIMPLIFY_PAGE_READS_PER_RUN]
    failures = []

    def read(job: dict) -> None:
        try:
            text = fetch_posting_page(str(job["url"]))
        except Exception as exc:
            failures.append(job)
            print(f"Posting page read failed url={job['url']} error={exc}", file=sys.stderr)
            return
        if text:
            job["description"] = text

    if pending:
        with ThreadPoolExecutor(PAGE_READ_WORKERS) as executor:
            list(executor.map(read, pending))
        rejected = sum(1 for job in pending if not matches(job))
        print(f"Read {len(pending)} posting pages for Simplify jobs "
              f"({len(failures)} failed, {rejected} now rejected)")
    return jobs


def fetch_conditional(connection: sqlite3.Connection, url: str) -> bytes | None:
    """GET with If-None-Match and gzip; None when the file has not changed."""
    row = connection.execute("SELECT etag FROM http_cache WHERE url = ?", (url,)).fetchone()
    headers = {"User-Agent": "personal-new-grad-job-watcher/1.0", "Accept-Encoding": "gzip"}
    if row and row[0]:
        headers["If-None-Match"] = row[0]
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
            body = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            etag = response.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None
        raise
    connection.execute(
        "INSERT INTO http_cache(url, etag) VALUES (?, ?) "
        "ON CONFLICT(url) DO UPDATE SET etag=excluded.etag",
        (url, etag),
    )
    return body


def fetch_simplify(
    connection: sqlite3.Connection, boards: list[dict], now: int, registry_path: Path
) -> list[tuple[str, list[dict]]]:
    last_checks = dict(connection.execute("SELECT source, last_checked FROM source_checks"))
    known = {registry_key(board) for board in boards}
    known |= {str(board["migrated_from"]).lower() for board in boards if board.get("migrated_from")}
    new_boards: list[dict] = []
    results = []
    for name, url in SIMPLIFY_LISTINGS.items():
        if now - int(last_checks.get(name, 0)) < SIMPLIFY_INTERVALS[name]:
            continue
        try:
            body = fetch_conditional(connection, url)
            if body is not None:
                listings = json.loads(body)
                new_boards += harvest_boards(listings, known, now)
                if name == "simplify-newgrad":
                    results.append(("simplify", with_page_descriptions(
                        connection, without_direct_duplicates(connection, simplify_jobs(listings, now))
                    )))
        except Exception as exc:
            print(f"Simplify source failed ({name}): {exc}", file=sys.stderr)
        finally:
            connection.execute(
                "INSERT INTO source_checks(source, last_checked) VALUES (?, ?) "
                "ON CONFLICT(source) DO UPDATE SET last_checked=excluded.last_checked",
                (name, now),
            )
    if new_boards:
        source = registry_path if registry_path.exists() else BOOTSTRAP_BOARDS_PATH
        current = json.loads(source.read_text()) if source.exists() else []
        write_registry(current + new_boards, registry_path)
        counts = Counter(board["provider"] for board in new_boards)
        print(f"Harvested {len(new_boards)} new boards: " + ", ".join(
            f"{provider} {count}" for provider, count in counts.most_common()
        ))
    return results


# --- Jobright discovery ---------------------------------------------------------------
# Enabled on 2026-11-28 by the owner's decision (see SOURCE_POLICY.md). Jobright
# publishes new-grad lists on GitHub every hour, covering many employers Simplify
# never lists. Their links go to jobright.ai, which the watcher never reads: the lists
# only say which employers are hiring. For an employer the watcher doesn't poll yet,
# it looks for the employer's own job board, first among the links on the employer's
# homepage (or the first careers page it links to), then under the employer's name on
# the Greenhouse, Lever and Ashby APIs, where a board counts only if it lists the same
# role (so a namesake is not added). The board joins the registry, and the posting
# that led to it is alerted straight from that board, with the employer's own link
# and description. Each employer is looked up once; one not found is retried weekly.
JOBRIGHT_LISTS = {
    "jobright-swe": "https://raw.githubusercontent.com/jobright-ai/2026-Software-Engineer-New-Grad/master/README.md",
    "jobright-data": "https://raw.githubusercontent.com/jobright-ai/2026-Data-Analysis-New-Grad/master/README.md",
}
JOBRIGHT_INTERVAL_SECONDS = 60 * 60
JOBRIGHT_MAX_AGE_DAYS = 2
JOBRIGHT_RESOLVE_PER_RUN = 8
JOBRIGHT_RESOLVE_WORKERS = 4
JOBRIGHT_RETRY_SECONDS = 7 * 24 * 60 * 60
JOBRIGHT_PROBE_PROVIDERS = ("greenhouse", "lever", "ashby")
JOBRIGHT_ROW_RE = re.compile(
    r"^\|\s*(?:\*\*(?:\[(?P<company>[^\]]*)\]\((?P<site>[^)]*)\)|(?P<plain>[^*|]+))\*\*|(?P<cont>↳))\s*\|"
    r"\s*\*\*\[(?P<title>.*?)\]\([^)]*\)\*\*\s*\|(?P<location>[^|]*)\|[^|]*\|(?P<date>[^|]*)\|"
)
LEGAL_SUFFIX_RE = re.compile(r"(?:,?\s+(?:inc|llc|ltd|corp|corporation|co|company|plc|gmbh|lp)\.?)+$", re.I)
LINK_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"'#\s]+)""", re.I)
CAREERS_LINK_RE = re.compile(r"career|jobs|join-?us|work-with-us|hiring|open-roles|openings", re.I)
# Hosts whose links name a job board. A link to greenhouse.io's own site is not one.
JOB_BOARD_LINK_HOSTS_RE = re.compile(
    r"^(?:(?:job-)?boards(?:\.eu)?\.greenhouse\.io|jobs(?:\.eu)?\.lever\.co|jobs\.ashbyhq\.com|"
    r"(?:jobs|careers)\.smartrecruiters\.com|apply\.workable\.com|[a-z0-9-]+\.recruitee\.com|"
    r".+\.myworkdayjobs\.com|.+\.myworkdaysite\.com|.+\.oraclecloud\.com|[a-z0-9-]+\.bamboohr\.com|"
    r"[a-z0-9-]+\.applytojob\.com|jobs\.jobvite\.com|ats\.rippling\.com|[a-z0-9-]+\.icims\.com|"
    r"recruiting2?\.ultipro\.com|[a-z0-9-]+\.rec\.pro\.ukg\.net|jobs\.gem\.com)$"
)


def jobright_day(text: str, today) -> object:
    try:
        day = datetime.strptime(f"{text.strip()} {today.year}", "%b %d %Y").date()
    except ValueError:
        return None
    if day > today + timedelta(days=1):  # "Dec 31" read on January 1
        day = day.replace(year=today.year - 1)
    return day


def jobright_rows(markdown: str, now: int) -> list[dict]:
    """The rows of a Jobright list posted in the last two days. A row that starts
    with "↳" is another role at the company of the row above."""
    today = datetime.fromtimestamp(now, timezone.utc).date()
    rows, company, site = [], "", ""
    for line in markdown.splitlines():
        match = JOBRIGHT_ROW_RE.match(line.strip())
        if not match:
            continue
        if not match.group("cont"):
            company = html.unescape((match.group("company") or match.group("plain") or "").strip())
            site = (match.group("site") or "").strip()
        day = jobright_day(match.group("date"), today)
        if company and day is not None and (today - day).days <= JOBRIGHT_MAX_AGE_DAYS:
            rows.append({
                "company": company, "site": site,
                "title": html.unescape(match.group("title").strip()),
                "location": match.group("location").strip(),
            })
    return rows


def company_key(name: object) -> str:
    return normalize_company(LEGAL_SUFFIX_RE.sub("", str(name or "").strip()))


def title_key(title: object) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(title or "").lower()))


def titles_match(first: object, second: object) -> bool:
    first, second = title_key(first), title_key(second)
    if not first or not second:
        return False
    return first == second or (min(len(first), len(second)) >= 12 and (first in second or second in first))


def page_links(url: str) -> list[str]:
    """The page's final URL and every link or embed on it, made absolute."""
    request = urllib.request.Request(url, headers={
        "User-Agent": "personal-new-grad-job-watcher/1.0",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(request, timeout=PAGE_READ_TIMEOUT_SECONDS) as response:
        final = response.geturl()
        body = response.read(PAGE_READ_MAX_BYTES)
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        text = body.decode(response.headers.get_content_charset() or "utf-8", "replace")
    return [final] + [urllib.parse.urljoin(final, html.unescape(link)) for link in LINK_RE.findall(text)]


def boards_in_links(links: list[str]) -> list[dict]:
    found = {}
    for link in links:
        host = urllib.parse.urlsplit(link).netloc.lower().split(":")[0]
        if not JOB_BOARD_LINK_HOSTS_RE.match(host):
            continue
        board = board_from_url(link)
        if board and board["provider"] in SUPPORTED_PROVIDERS:
            found.setdefault(registry_key(board), board)
    return list(found.values())


def boards_on_site(site: str, company: str) -> list[dict]:
    """Job boards that the employer's homepage, or the first careers page it links to,
    point at, the one named most like the employer first."""
    if not site.startswith(("http://", "https://")):
        return []
    try:
        links = page_links(site)
    except Exception:
        return []
    found = boards_in_links(links)
    if not found:
        careers = [link for link in links[1:] if CAREERS_LINK_RE.search(urllib.parse.urlsplit(link).path)
                   or CAREERS_LINK_RE.search(urllib.parse.urlsplit(link).netloc.split(".")[0])]
        for link in careers[:1]:
            try:
                found = boards_in_links(page_links(link))
            except Exception:
                found = []
    key = company_key(company)

    def unlikeness(board: dict) -> int:
        name = company_key(board_company(board))
        return 0 if name == key else 1 if name and (name in key or key in name) else 2

    return sorted(found, key=unlikeness)


def slug_guesses(company: str, site: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", LEGAL_SUFFIX_RE.sub("", company.strip()).lower())
    guesses = ["".join(words), "-".join(words)]
    host = urllib.parse.urlsplit(site).netloc.lower().split(":")[0]
    labels = [label for label in host.split(".")[:-1] if label not in ("www", "careers", "jobs")]
    if labels:
        guesses.append(labels[0])
    return [guess for guess in dict.fromkeys(guesses) if len(guess) >= 2]


def board_titles(board: dict) -> dict | None:
    """Job ID to title for every posting on a Greenhouse, Lever or Ashby board, or None
    when there is no such board."""
    slug = quoted_slug(board)
    try:
        if board["provider"] == "greenhouse":
            items = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").get("jobs") or []
            return {str(item.get("id")): str(item.get("title") or "") for item in items}
        if board["provider"] == "lever":
            items = fetch_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
            return {str(item.get("id")): str(item.get("text") or "")
                    for item in items or [] if isinstance(item, dict)}
        if board["provider"] == "ashby":
            items = fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").get("jobs") or []
            return {str(item.get("jobUrl") or item.get("id")): str(item.get("title") or "")
                    for item in items if item.get("isListed", True)}
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return None
        raise
    return None


def resolve_employer(company: str, site: str, titles: list[str], denied: set[str]) -> tuple:
    """(board, its titles or None) for the employer's own job board, or (None, None)."""
    for board in boards_on_site(site, company):
        if registry_key(board) not in denied:
            return board, None
    for slug in slug_guesses(company, site):
        for provider in JOBRIGHT_PROBE_PROVIDERS:
            board = {"provider": provider, "slug": slug}
            if registry_key(board) in denied:
                continue
            try:
                listed = board_titles(board)
            except Exception:
                continue
            if listed and any(titles_match(title, wanted) for title in listed.values() for wanted in titles):
                return board, listed
    return None, None


def discovery_jobs(board: dict, listed: dict, titles: list[str], now: int) -> list[dict]:
    """The board's own copies of the roles Jobright listed, read the way the board's
    reader reads them (so only recent postings, with full descriptions)."""
    matched = {job_id for job_id, title in listed.items() if any(titles_match(title, want) for want in titles)}
    if not matched:
        return []
    if board["provider"] == "greenhouse":
        jobs = fetch_greenhouse_board({**board, "_known_ids": frozenset(set(listed) - matched)}, now)
    else:
        jobs = read_board(board)
    return [job for job in jobs if any(titles_match(job.get("title"), want) for want in titles)]


def fetch_jobright(
    connection: sqlite3.Connection, boards: list[dict], now: int, registry_path: Path
) -> list[tuple[str, list[dict]]]:
    last_checks = dict(connection.execute("SELECT source, last_checked FROM source_checks"))
    rows = []
    for name, url in JOBRIGHT_LISTS.items():
        if now - int(last_checks.get(name, 0)) < JOBRIGHT_INTERVAL_SECONDS:
            continue
        try:
            body = fetch_conditional(connection, url)
            if body is not None:
                rows += jobright_rows(body.decode("utf-8", "replace"), now)
        except Exception as exc:
            print(f"Jobright list failed ({name}): {exc}", file=sys.stderr)
        finally:
            connection.execute(
                "INSERT INTO source_checks(source, last_checked) VALUES (?, ?) "
                "ON CONFLICT(source) DO UPDATE SET last_checked=excluded.last_checked",
                (name, now),
            )
    if not rows:
        return []
    known_companies = {company_key(board_company(board)) for board in boards}
    known_boards = {registry_key(board) for board in boards}
    known_boards |= {str(board["migrated_from"]).lower() for board in boards if board.get("migrated_from")}
    tried = {company: (board_key, tried_at) for company, board_key, tried_at in connection.execute(
        "SELECT company, board_key, tried_at FROM discovered_companies"
    )}
    denied = load_board_denylist()
    wanted: dict[str, dict] = {}
    for row in rows:
        key = company_key(row["company"])
        board_key, tried_at = tried.get(key, ("", None))
        if (not key or key in known_companies or normalize_company(row["company"]) in EXCLUDED_COMPANIES
                or "united states" not in row["location"].lower() or board_key
                or (tried_at is not None and now - tried_at < JOBRIGHT_RETRY_SECONDS)):
            continue
        titles = wanted.setdefault(key, {"company": row["company"], "site": row["site"], "titles": []})["titles"]
        if row["title"] not in titles:  # a role can be on both lists
            titles.append(row["title"])
    batch = list(wanted.items())[:JOBRIGHT_RESOLVE_PER_RUN]

    def resolve(item):
        key, entry = item
        try:
            return key, entry, resolve_employer(entry["company"], entry["site"], entry["titles"], denied)
        except Exception as exc:
            print(f"Jobright lookup failed ({entry['company']}): {exc}", file=sys.stderr)
            return key, entry, (None, None)

    with ThreadPoolExecutor(max_workers=JOBRIGHT_RESOLVE_WORKERS) as executor:
        resolved = list(executor.map(resolve, batch))
    new_boards, jobs = [], []
    for key, entry, (board, listed) in resolved:
        if (board and board["provider"] in JOBRIGHT_PROBE_PROVIDERS and listed is None
                and registry_key(board) not in known_boards):
            try:  # a board linked from the employer's site may be gone
                listed = board_titles(board)
            except Exception:
                listed = None
            if listed is None:
                board = None
        board_key = registry_key(board) if board else ""
        connection.execute(
            "INSERT INTO discovered_companies(company, board_key, tried_at) VALUES (?, ?, ?) "
            "ON CONFLICT(company) DO UPDATE SET board_key=excluded.board_key, tried_at=excluded.tried_at",
            (key, board_key, now),
        )
        if not board or board_key in known_boards:
            continue
        known_boards.add(board_key)
        board = {**board, "company": entry["company"], "source": "jobright"}
        new_boards.append(board)
        if board["provider"] in JOBRIGHT_PROBE_PROVIDERS:
            try:
                jobs += discovery_jobs(board, listed or {}, entry["titles"], now)
            except Exception as exc:
                print(f"Jobright posting read failed ({board_key}): {exc}", file=sys.stderr)
    if new_boards:
        source = registry_path if registry_path.exists() else BOOTSTRAP_BOARDS_PATH
        current = json.loads(source.read_text()) if source.exists() else []
        write_registry(current + new_boards, registry_path)
        print(f"Jobright: looked up {len(resolved)} employers, added {len(new_boards)} boards: "
              + ", ".join(registry_key(board) for board in new_boards))
    elif resolved:
        print(f"Jobright: looked up {len(resolved)} employers, added no boards")
    # The postings found here are already limited to recent ones, so the source needs
    # no silent first run.
    connection.execute("INSERT OR IGNORE INTO initialized_boards(board_key) VALUES ('aggregator:jobright')")
    return [("jobright", jobs)]


# --- VC portfolio job boards (board discovery) ---------------------------------------
# Enabled on 2026-12-03 by the owner's decision (see SOURCE_POLICY.md): the watcher has
# to know the startups and AI labs that never appear on Simplify's lists. Venture firms
# run public job boards for their portfolio companies on Getro, and most of their links
# point at the company's own Greenhouse, Ashby, Lever or Workday board. The boards are
# read for entry-level US software and data jobs only to learn those company boards,
# which join the registry like Simplify's; Getro's own listings are never alerted.
GETRO_NETWORKS = {
    "accel": 8672, "general-catalyst": 222, "khosla": 257, "insight": 246, "thrive": 2105,
    "menlo": 767, "ggv": 764, "8vc": 1005, "nfx": 307,
    # Added 2026-12-03 for small AI and deep-tech companies.
    "sv-angel": 880, "lux": 103, "firstmark": 45303, "foundation": 941, "innovation-endeavors": 156,
    "madrona": 151, "scale-vp": 776, "headline": 3293, "lerer-hippeau": 120,
}
GETRO_SEARCH_URL = "https://api.getro.com/api/v2/collections/{network}/search/jobs"
GETRO_FILTERS = {
    "searchable_locations": ["United States"], "seniority": ["entry_level", "associate"],
    "job_functions": ["Software Engineering", "Data Science", "IT"],
}
GETRO_INTERVAL_SECONDS = 3 * 60 * 60
GETRO_MAX_PAGES = 15
GETRO_MAX_AGE_SECONDS = 14 * 24 * 60 * 60


def getro_jobs(network: int, now: int) -> list[dict]:
    """The network's entry-level US software and data jobs, newest first, back to two
    weeks (20 a page, at most GETRO_MAX_PAGES pages)."""
    found = []
    for page in range(GETRO_MAX_PAGES):
        payload = fetch_json(GETRO_SEARCH_URL.format(network=network), json.dumps({
            "hitsPerPage": 20, "page": page, "filters": GETRO_FILTERS, "query": "",
        }).encode())
        jobs = (payload.get("results") or {}).get("jobs") or []
        found += jobs
        stamps = [parse_job_datetime(job.get("created_at")) for job in jobs]
        if len(jobs) < 20 or all(stamp is not None and now - stamp > GETRO_MAX_AGE_SECONDS for stamp in stamps):
            break
    return found


def getro_boards(jobs: list[dict], known_keys: set[str], source: str) -> list[dict]:
    """New registry boards named by the jobs' links."""
    found = []
    for job in jobs:
        company = str((job.get("organization") or {}).get("name") or "").strip()
        if not company or normalize_company(company) in EXCLUDED_COMPANIES:
            continue
        board = board_from_url(str(job.get("url") or ""), company)
        if not board or board["provider"] not in SUPPORTED_PROVIDERS:
            continue
        key = registry_key(board)
        if key not in known_keys:
            known_keys.add(key)
            found.append({**board, "source": source})
    return found


def fetch_getro(
    connection: sqlite3.Connection, boards: list[dict], now: int, registry_path: Path
) -> None:
    last_checks = dict(connection.execute("SELECT source, last_checked FROM source_checks"))
    known = {registry_key(board) for board in boards}
    known |= {str(board["migrated_from"]).lower() for board in boards if board.get("migrated_from")}
    known |= load_board_denylist()
    new_boards: list[dict] = []
    for name, network in GETRO_NETWORKS.items():
        source = f"getro-{name}"
        if now - int(last_checks.get(source, 0)) < GETRO_INTERVAL_SECONDS:
            continue
        try:
            new_boards += getro_boards(getro_jobs(network, now), known, source)
        except Exception as exc:
            print(f"Getro board failed ({name}): {exc}", file=sys.stderr)
        finally:
            connection.execute(
                "INSERT INTO source_checks(source, last_checked) VALUES (?, ?) "
                "ON CONFLICT(source) DO UPDATE SET last_checked=excluded.last_checked",
                (source, now),
            )
    if new_boards:
        source_path = registry_path if registry_path.exists() else BOOTSTRAP_BOARDS_PATH
        current = json.loads(source_path.read_text()) if source_path.exists() else []
        write_registry(current + new_boards, registry_path)
        counts = Counter(board["provider"] for board in new_boards)
        print(f"Getro: added {len(new_boards)} portfolio boards: " + ", ".join(
            f"{provider} {count}" for provider, count in counts.most_common()
        ))


# --- YC directory and Hacker News "Who is hiring" (board discovery) -------------------
# Enabled on 2026-12-03 by the owner's decision (see SOURCE_POLICY.md): small labs and
# startups, where few people apply, rarely reach Simplify's lists. Every hour the YC
# company directory (the public yc-oss mirror of YC's directory on GitHub Pages) names
# the small YC tech companies that are hiring in the US; each one the registry lacks
# gets a YC jobs-page board. Twice a day the last two months of Hacker News "Who is
# hiring" threads (through HN's public Algolia API) are read for links to job boards.
# Neither source is ever alerted itself.
YC_DIRECTORY_URL = "https://yc-oss.github.io/api/companies/hiring.json"
# The mirror is rebuilt once a day at no fixed time (04:42 to 19:16 UTC in the week to
# 2026-12-02); an hourly conditional GET is usually a 304 and sees each rebuild within
# the hour.
YC_DIRECTORY_INTERVAL_SECONDS = 60 * 60
YC_MAX_TEAM_SIZE = 300
YC_TECH_TAGS = {
    "AI", "Machine Learning", "Generative AI", "AI Assistant", "Developer Tools", "Infrastructure",
    "Robotics", "Computer Vision", "Open Source", "API", "Deep Learning", "Data Engineering", "NLP",
    "Hard Tech", "Cloud Computing", "DevOps", "Security", "Cybersecurity", "Databases", "AIOps",
    "Semiconductors", "Analytics", "Big Data", "LLMs", "Autonomous Vehicles", "Drones",
    "Quantum Computing", "Data Science", "Conversational AI", "AI Infrastructure",
}
# Aerospace and defense are excluded by default (see DEFAULT_EXCLUDED_COMPANIES); YC's
# tags and subindustries catch the small ones no name list knows.
YC_EXCLUDED_TAGS = {"Aerospace", "Drones", "Space Exploration", "Defense", "Satellites"}
YC_EXCLUDED_SUBINDUSTRY_RE = re.compile(r"defense|aviation and space|drones", re.I)
HN_SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=20"
HN_ITEM_URL = "https://hn.algolia.com/api/v1/items/{id}"
HN_INTERVAL_SECONDS = 12 * 60 * 60
HN_MAX_THREAD_AGE_SECONDS = 65 * 24 * 60 * 60
HN_LINK_RE = re.compile(r'href="([^"]+)"')


def yc_hiring_companies(companies: list[dict]) -> list[dict]:
    """Small YC tech companies hiring in the US (or remotely)."""
    picked = []
    for company in companies if isinstance(companies, list) else []:
        regions = set(company.get("regions") or [])
        in_us = bool(regions & {"United States of America", "America / Canada", "Remote"}) \
            or "US" in str(company.get("all_locations") or "")
        if (company.get("status") == "Active" and company.get("isHiring") and in_us
                and set(company.get("tags") or []) & YC_TECH_TAGS
                and not set(company.get("tags") or []) & YC_EXCLUDED_TAGS
                and not YC_EXCLUDED_SUBINDUSTRY_RE.search(str(company.get("subindustry") or ""))
                and 0 < int(company.get("team_size") or 0) <= YC_MAX_TEAM_SIZE and company.get("slug")):
            picked.append(company)
    return picked


def add_discovered_boards(new_boards: list[dict], registry_path: Path, label: str) -> None:
    source_path = registry_path if registry_path.exists() else BOOTSTRAP_BOARDS_PATH
    current = json.loads(source_path.read_text()) if source_path.exists() else []
    # Checked against the file itself, not only the caller's list: a board another
    # source wrote since the run started is not added twice.
    present = {registry_key(board) for board in current}
    new_boards = [board for board in new_boards if registry_key(board) not in present]
    if not new_boards:
        return
    write_registry(current + new_boards, registry_path)
    counts = Counter(board["provider"] for board in new_boards)
    print(f"{label}: added {len(new_boards)} boards: " + ", ".join(
        f"{provider} {count}" for provider, count in counts.most_common()))


def source_due(connection: sqlite3.Connection, source: str, now: int, interval: int) -> bool:
    row = connection.execute("SELECT last_checked FROM source_checks WHERE source = ?", (source,)).fetchone()
    if row and now - int(row[0]) < interval:
        return False
    connection.execute(
        "INSERT INTO source_checks(source, last_checked) VALUES (?, ?) "
        "ON CONFLICT(source) DO UPDATE SET last_checked=excluded.last_checked",
        (source, now),
    )
    return True


def fetch_yc_directory(
    connection: sqlite3.Connection, boards: list[dict], now: int, registry_path: Path
) -> None:
    if not source_due(connection, "yc-directory", now, YC_DIRECTORY_INTERVAL_SECONDS):
        return
    try:
        body = fetch_conditional(connection, YC_DIRECTORY_URL)
        companies = yc_hiring_companies(json.loads(body)) if body is not None else []
    except Exception as exc:
        print(f"YC directory failed: {exc}", file=sys.stderr)
        return
    known_keys = {registry_key(board) for board in boards} | load_board_denylist()
    known_names = {company_key(board_company(board)) for board in boards}
    new_boards = []
    for company in companies:
        board = {"provider": "yc", "slug": str(company["slug"]).lower(), "company": str(company.get("name") or "")}
        name = company_key(board["company"])
        if (registry_key(board) in known_keys or not name or name in known_names
                or normalize_company(board["company"]) in EXCLUDED_COMPANIES):
            continue
        known_keys.add(registry_key(board))
        known_names.add(name)
        new_boards.append({**board, "source": "yc-directory"})
    add_discovered_boards(new_boards, registry_path, "YC directory")


def hn_company(comment_html: str) -> str:
    """ "Acme AI | Founding Engineer | SF" -> "Acme AI" (Who is hiring posts lead with it)."""
    first = re.split(r"<p>|\n", html.unescape(comment_html or ""), maxsplit=1)[0]
    name = re.sub(r"<[^>]+>", "", first).split("|")[0].strip()
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name)
    name = re.sub(r"\s*\(?\bYC\b\s*['\u2019]?\s*[A-Z]?\d{2,4}\)?\s*$", "", name)  # "Mastra YC'25"
    return name if 1 < len(name) <= 40 else ""


def fetch_hn_hiring(
    connection: sqlite3.Connection, boards: list[dict], now: int, registry_path: Path
) -> None:
    if not source_due(connection, "hn-whoishiring", now, HN_INTERVAL_SECONDS):
        return
    known_keys = {registry_key(board) for board in boards} | load_board_denylist()
    known_keys |= {str(board["migrated_from"]).lower() for board in boards if board.get("migrated_from")}
    new_boards = []
    try:
        stories = [
            hit for hit in (fetch_json(HN_SEARCH_URL).get("hits") or [])
            if str(hit.get("title") or "").lower().startswith("ask hn: who is hiring")
            and now - int(hit.get("created_at_i") or 0) <= HN_MAX_THREAD_AGE_SECONDS
        ]
        for story in stories:
            thread = fetch_json(HN_ITEM_URL.format(id=story["objectID"]))
            for comment in thread.get("children") or []:
                text = str(comment.get("text") or "")
                company = hn_company(text)
                if company and normalize_company(company) in EXCLUDED_COMPANIES:
                    continue
                for link in HN_LINK_RE.findall(html.unescape(text)):
                    board = board_from_url(html.unescape(link), company)
                    if not board or board["provider"] not in SUPPORTED_PROVIDERS:
                        continue
                    if registry_key(board) not in known_keys:
                        known_keys.add(registry_key(board))
                        new_boards.append({**board, "source": "hn-whoishiring"})
    except Exception as exc:
        print(f"HN Who is hiring failed: {exc}", file=sys.stderr)
    add_discovered_boards(new_boards, registry_path, "HN Who is hiring")


def fetch_text(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/rss+xml, application/atom+xml, application/json, text/xml",
            "User-Agent": "personal-new-grad-job-watcher/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode(response.headers.get_content_charset() or "utf-8")


def fetch_feed_jobs(feed: dict) -> list[dict]:
    raw = fetch_text(str(feed["url"]))
    items = []
    if raw.lstrip().startswith(("{", "[")):
        payload = json.loads(raw)
        items = payload.get("items", payload if isinstance(payload, list) else [])
    else:
        root = ET.fromstring(raw)
        elements = (
            root.findall(".//item")
            or root.findall("{*}entry")
            or root.findall(".//job")
        )
        for element in elements:
            values = {}
            for child in element:
                key = child.tag.rsplit("}", 1)[-1]
                if key == "link" and not (child.text or "").strip():
                    values[key] = child.attrib.get("href", "")
                else:
                    values[key] = child.text or ""
            items.append(values)
    jobs = []
    default_location = "United States" if feed.get("us_only") is True else ""
    for item in items:
        url = item.get("url") or item.get("external_url") or item.get("link") or ""
        content = item.get("content_html") or item.get("content_text") or item.get("description") or item.get("summary") or ""
        location = item.get("location") or ", ".join(filter(None, [
            str(item.get("city", "")),
            str(item.get("state", "")),
            str(item.get("country", "")),
        ])) or default_location
        jobs.append(aggregator_job(
            f'feed:{feed["name"]}',
            item.get("id") or item.get("guid") or url,
            plain_text(str(item.get("title", ""))),
            str(item.get("company") or feed.get("company") or feed["name"]),
            str(location),
            str(url),
            plain_text(str(content)),
            item.get("date_published") or item.get("date_modified") or item.get("pubDate") or item.get("published") or item.get("updated") or item.get("date") or item.get("datePosted"),
            feed.get("us_only") is True,
        ))
    return jobs


def aggregator_job(
    source: str,
    job_id: object,
    title: str,
    company: str,
    location: str,
    url: str,
    description: str,
    posted_at: object | None = None,
    us_scope: bool = True,
) -> dict:
    return {
        "source": source,
        "board_key": f"aggregator:{source}",
        "id": f"{source}:{job_id}",
        "title": title,
        "company_name": company,
        "locations": [value for value in [location, "United States" if us_scope else ""] if value],
        "url": url,
        "description": description,
        "posted_at": posted_at,
        "active": True,
        "is_visible": True,
    }


def fetch_adzuna_jobs(app_id: str, app_key: str) -> list[dict]:
    query = urllib.parse.urlencode({
        "app_id": app_id,
        "app_key": app_key,
        "results_per_page": 50,
        "what": "software engineer OR data engineer OR machine learning engineer OR AI engineer OR data scientist OR new grad OR entry level",
        "where": "United States",
        "sort_by": "date",
        "content-type": "application/json",
    })
    payload = fetch_json(f"https://api.adzuna.com/v1/api/jobs/us/search/1?{query}")
    jobs = []
    for item in payload.get("results", []):
        location = item.get("location") or {}
        company = item.get("company") or {}
        jobs.append(aggregator_job(
            "adzuna",
            item.get("id"),
            str(item.get("title", "")),
            str(company.get("display_name", "Unknown company")),
            str(location.get("display_name", "United States")),
            str(item.get("redirect_url", "")),
            str(item.get("description", "")),
            item.get("created"),
        ))
    return jobs


def fetch_jooble_jobs(api_key: str) -> list[dict]:
    body = json.dumps({
        "keywords": (
            "software engineer, data engineer, machine learning engineer, "
            "AI engineer, data scientist, new grad, entry level"
        ),
        "location": "United States",
        "page": "1",
        "ResultOnPage": "50",
        "companysearch": "false",
    }).encode()
    payload = fetch_json(
        f"https://jooble.org/api/{urllib.parse.quote(api_key, safe='')}", data=body
    )
    return [
        aggregator_job(
            "jooble",
            item.get("id"),
            str(item.get("title", "")),
            str(item.get("company", "Unknown company")),
            str(item.get("location", "United States")),
            str(item.get("link", "")),
            str(item.get("snippet", "")),
            item.get("updated") or item.get("created") or item.get("date"),
        )
        for item in payload.get("jobs", [])
    ]


def fetch_jobicy_jobs() -> list[dict]:
    payload = fetch_json("https://jobicy.com/api/v2/remote-jobs?count=100&geo=usa")
    return [
        aggregator_job(
            "jobicy",
            item.get("id") or item.get("jobSlug"),
            str(item.get("jobTitle", "")),
            str(item.get("companyName", "Unknown company")),
            str(item.get("jobGeo", "United States / Remote")),
            str(item.get("url", "")),
            plain_text(str(item.get("jobDescription") or item.get("jobExcerpt") or "")),
            item.get("pubDate") or item.get("datePosted"),
        )
        for item in payload.get("jobs", [])
    ]


def fetch_due_aggregators(
    connection: sqlite3.Connection, now: int
) -> list[tuple[str, list[dict]]]:
    configured = []
    configured.append(("jobicy", fetch_jobicy_jobs))
    adzuna_id = os.environ.get("JOB_WATCHER_ADZUNA_APP_ID")
    adzuna_key = os.environ.get("JOB_WATCHER_ADZUNA_APP_KEY")
    if adzuna_id and adzuna_key:
        configured.append(("adzuna", lambda: fetch_adzuna_jobs(adzuna_id, adzuna_key)))
    jooble_key = os.environ.get("JOB_WATCHER_JOOBLE_API_KEY")
    if jooble_key:
        configured.append(("jooble", lambda: fetch_jooble_jobs(jooble_key)))

    last_checks = dict(connection.execute("SELECT source, last_checked FROM source_checks"))
    results = []
    for source, fetcher in configured:
        interval = AGGREGATOR_INTERVALS.get(source, AGGREGATOR_INTERVAL_SECONDS)
        if now - int(last_checks.get(source, 0)) < interval:
            continue
        try:
            results.append((source, fetcher()))
        except Exception as exc:
            print(f"Aggregator source failed ({source}): {exc}", file=sys.stderr)
        finally:
            connection.execute(
                "INSERT INTO source_checks(source, last_checked) VALUES (?, ?) "
                "ON CONFLICT(source) DO UPDATE SET last_checked=excluded.last_checked",
                (source, now),
            )
    return results


def fetch_due_feeds(
    connection: sqlite3.Connection, feeds: list[dict], now: int
) -> tuple[list[tuple[str, list[dict]]], list[str]]:
    last_checks = dict(connection.execute("SELECT source, last_checked FROM source_checks"))
    results = []
    failures = []
    for feed in feeds:
        source = f'feed:{feed["name"]}'
        interval = max(
            int(feed.get("interval_seconds", FEED_INTERVAL_SECONDS)),
            FEED_INTERVAL_SECONDS,
        )
        if now - int(last_checks.get(source, 0)) < interval:
            continue
        try:
            results.append((source, fetch_feed_jobs(feed)))
        except Exception as exc:
            failures.append(source)
            print(f"Feed source failed ({source}): {exc}", file=sys.stderr)
        finally:
            connection.execute(
                "INSERT INTO source_checks(source, last_checked) VALUES (?, ?) "
                "ON CONFLICT(source) DO UPDATE SET last_checked=excluded.last_checked",
                (source, now),
            )
    return results, failures


def heartbeat_message(
    connection: sqlite3.Connection, now: int
) -> tuple[str, int | None]:
    row = connection.execute("SELECT last_run FROM heartbeat WHERE id = 1").fetchone()
    if not row:
        return "Heartbeat initialized", None
    last_run = int(row[0])
    gap = now - last_run
    if gap > HEARTBEAT_GRACE_SECONDS:
        return (
            f"Heartbeat gap detected: last run was {gap // 60} minutes ago "
            f"(expected every {HEARTBEAT_EXPECTED_SECONDS // 60} minutes)",
            last_run,
        )
    return (
        f"Heartbeat OK: last run was {max(gap // 60, 0)} minutes ago",
        last_run,
    )


def record_heartbeat(connection: sqlite3.Connection, now: int) -> None:
    connection.execute(
        "INSERT INTO heartbeat(id, last_run) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_run=excluded.last_run",
        (now,),
    )


def fetch_direct_batch(
    boards: list[dict],
) -> tuple[list[tuple[dict, list[dict]]], list[tuple[dict, Exception]]]:
    if not boards:
        return [], []
    results = []
    failures = []
    lanes: dict[str, list[dict]] = {}
    for board in boards:
        if board.get("provider") == "workday":
            lanes.setdefault(workday_host(str(board["slug"])), []).append(board)
    others = [board for board in boards if board.get("provider") != "workday"]
    deadline = time.monotonic() + WORKDAY_HOST_BUDGET_SECONDS

    def settle(board: dict, outcome: object) -> None:
        if not isinstance(outcome, BaseException):
            results.append(outcome)
            return
        failures.append((board, outcome))
        if not is_workday_host_busy(outcome):  # deferrals are summarized per host below
            print(
                "ATS source failed "
                f'provider={board.get("provider")} '
                f'slug={board.get("slug")} '
                f'url={board.get("url")} '
                f"error={outcome}",
                file=sys.stderr,
            )

    with ThreadPoolExecutor(max_workers=8) as executor, \
            ThreadPoolExecutor(max_workers=max(len(lanes), 1)) as lane_executor:
        futures = {executor.submit(fetch_direct_board, board): board for board in others}
        futures.update({
            lane_executor.submit(read_workday_lane, lane, deadline): host
            for host, lane in lanes.items()
        })
        for future in as_completed(futures):
            if isinstance(futures[future], str):  # a Workday host's lane
                outcomes = future.result()
                for board, outcome in outcomes:
                    settle(board, outcome)
                report_workday_lane(futures[future], outcomes)
                continue
            try:
                outcome = future.result()
            except Exception as exc:
                outcome = exc
            settle(futures[future], outcome)
    return results, failures


def read_workday_lane(boards: list[dict], deadline: float) -> list[tuple[dict, object]]:
    """Read one Workday host's boards in due order (oldest first): one at a time on a
    slow host, WORKDAY_FAST_HOST_WORKERS at a time elsewhere. Once the host has
    answered 429, or the lane's budget is spent, the remaining boards are deferred:
    they keep their old check time, so they lead the next run's lane."""
    queue = deque(boards)
    outcomes: list[tuple[dict, object]] = []

    def work() -> None:
        while True:
            try:
                board = queue.popleft()
            except IndexError:
                return
            with _workday_lock:
                throttled = workday_host(str(board["slug"])) in _workday_throttled
            if throttled or time.monotonic() >= deadline:
                outcomes.append((board, workday_host_busy(str(board["slug"]))))
                continue
            try:
                outcomes.append((board, fetch_direct_board(board)))
            except Exception as exc:
                outcomes.append((board, exc))

    slow = bool(boards) and workday_host(str(boards[0]["slug"])) in WORKDAY_SLOW_HOST_SPACING_SECONDS
    workers = 1 if slow else WORKDAY_FAST_HOST_WORKERS
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for future in [pool.submit(work) for _ in range(workers)]:
            future.result()
    return outcomes


def is_workday_host_busy(exc: BaseException) -> bool:
    return isinstance(exc, urllib.error.HTTPError) and exc.code == 429 and exc.msg == WORKDAY_HOST_BUSY


def report_workday_lane(host: str, outcomes: list[tuple[dict, object]]) -> None:
    deferred = sum(1 for _, outcome in outcomes
                   if isinstance(outcome, BaseException) and is_workday_host_busy(outcome))
    if deferred:
        read = sum(1 for _, outcome in outcomes if not isinstance(outcome, BaseException))
        with _workday_lock:
            reason = "after a 429" if host in _workday_throttled else "budget spent"
        print(f"Workday {host}: read {read} boards, deferred {deferred} to the next run ({reason})")


def find_migrated_board(board: dict, fetch=None) -> dict | None:
    """Return the same slug on another ATS if it has listed jobs there."""
    fetch = fetch or fetch_json
    if "/" in str(board["slug"]):
        return None
    denied = load_board_denylist()
    if registry_key(board) in denied:
        return None
    old_key = f'{board["provider"]}:{board["slug"]}'
    family = "lever" if board["provider"].startswith("lever") else board["provider"]
    slug = quoted_slug(board)
    for provider, template in MIGRATION_PROBE_URLS.items():
        if provider == family:
            continue
        try:
            payload = fetch(template.format(slug=slug))
        except Exception:
            continue
        if isinstance(payload, dict):
            jobs = payload.get("jobs") or []
        elif isinstance(payload, list):
            jobs = payload
        else:
            jobs = []
        if f'{provider}:{str(board["slug"]).lower()}' in denied:
            continue
        if any(isinstance(job, dict) and job.get("isListed", True) for job in jobs):
            return {"provider": provider, "slug": board["slug"], "migrated_from": old_key}
    return None


def find_board_migrations(boards: list[dict]) -> list[tuple[dict, dict | None]]:
    if not boards:
        return []
    with ThreadPoolExecutor(max_workers=4) as executor:
        return list(zip(boards, executor.map(find_migrated_board, boards)))


def save_board_migration(old_board: dict, new_board: dict, registry_path: Path) -> None:
    source = registry_path if registry_path.exists() else BOOTSTRAP_BOARDS_PATH
    boards = json.loads(source.read_text())
    old_key = f'{old_board["provider"]}:{old_board["slug"]}'
    new_key = f'{new_board["provider"]}:{new_board["slug"]}'
    updated = []
    replaced = False
    for board in boards:
        key = f'{board.get("provider")}:{board.get("slug")}'
        if key == new_key:
            continue
        if key == old_key:
            updated.append({**board, **new_board})
            replaced = True
        else:
            updated.append(board)
    if not replaced:
        updated.append(new_board)
    temporary = registry_path.with_name(f".{registry_path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(updated, indent=2) + "\n")
    os.replace(temporary, registry_path)


def apply_board_migration(
    connection: sqlite3.Connection,
    old_board: dict,
    new_board: dict,
    registry_path: Path,
) -> None:
    old_key = f'{old_board["provider"]}:{old_board["slug"]}'
    new_key = f'{new_board["provider"]}:{new_board["slug"]}'
    # The company was already baselined under its old board; don't swallow its
    # fresh jobs as a second silent baseline.
    if connection.execute(
        "SELECT 1 FROM initialized_boards WHERE board_key = ?", (old_key,)
    ).fetchone():
        connection.execute(
            "INSERT OR IGNORE INTO initialized_boards(board_key) VALUES (?)", (new_key,)
        )
    connection.execute("DELETE FROM board_stats WHERE board_key = ?", (old_key,))
    save_board_migration(old_board, new_board, registry_path)


def deliver_email(subject: str, text_body: str, html_body: str, idempotency_key: str) -> None:
    recipient = os.environ.get("JOB_WATCHER_TO")
    if not recipient:
        raise RuntimeError("JOB_WATCHER_TO is not configured")
    resend_key = os.environ.get("JOB_WATCHER_RESEND_API_KEY")
    if resend_key:
        payload = json.dumps({
            "from": "Job Watcher <onboarding@resend.dev>",
            "to": [recipient],
            "subject": subject,
            "text": text_body,
            "html": html_body,
        }).encode()
        request = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            headers={
                "Authorization": f"Bearer {resend_key}",
                "Content-Type": "application/json",
                "Idempotency-Key": idempotency_key,
                "User-Agent": "personal-new-grad-job-watcher/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30):
            return

    sender = os.environ.get("JOB_WATCHER_GMAIL", recipient)
    password = os.environ.get("JOB_WATCHER_GMAIL_APP_PASSWORD")
    if not password:
        raise RuntimeError("No email provider is configured")
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, recipient, subject
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as smtp:
        smtp.login(sender, password.replace(" ", ""))
        smtp.send_message(message)



PUSH_MAX_PER_RUN = 5


def send_push(jobs: list[dict]) -> None:
    """Phone alerts through ntfy, sent before the email so you can apply first."""
    topic = os.environ.get("JOB_WATCHER_NTFY_TOPIC")
    if not topic or not jobs:
        return
    server = os.environ.get("JOB_WATCHER_NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    ordered = sorted(jobs, key=lambda job: -(job_posted_timestamp(job) or 0))
    messages = [{
        "topic": topic,
        "title": f'{display_company_name(job.get("company_name"))}: {job.get("title", "")}'[:250],
        "message": " · ".join(filter(None, [
            ", ".join(str(value) for value in (job.get("locations") or [])[:2]),
            f"Posted {posted_label(job)}",
            experience_summary(job),
        ])),
        "click": str(job.get("url") or ""),
        "tags": ["briefcase"],
        "priority": 4,
    } for job in ordered[:PUSH_MAX_PER_RUN]]
    if len(jobs) > PUSH_MAX_PER_RUN:
        messages.append({
            "topic": topic,
            "title": f"+{len(jobs) - PUSH_MAX_PER_RUN} more new roles",
            "message": "The email has the full list.",
            "priority": 3,
        })
    for message in messages:
        request = urllib.request.Request(
            server, data=json.dumps(message).encode(), method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "personal-new-grad-job-watcher/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10):
                pass
        except Exception as exc:
            print(f"Push notification failed: {exc}", file=sys.stderr)


def display_company_name(value: object) -> str:
    raw = plain_text(str(value or "Unknown company")).strip()
    if not raw:
        return "Unknown company"

    special_names = {
        "sonyinteractiveentertainmentglobal": "Sony Interactive Entertainment Global",
        "sony interactive entertainment global": "Sony Interactive Entertainment Global",
    }
    normalized = raw.lower().replace("-", " ").replace("_", " ").strip()
    if normalized in special_names:
        return special_names[normalized]

    cleaned = raw.replace("_", " ").replace("-", " ").strip()
    if " " in cleaned:
        return " ".join(part.capitalize() if part.islower() else part for part in cleaned.split())

    return cleaned


def send_email(jobs: list[dict], subject_prefix: str = "") -> None:
    subject = f"{subject_prefix}{len(jobs)} new US tech job{'s' if len(jobs) != 1 else ''}"
    rows = []
    text_rows = [
        f"{'Cat':<8} {'Role':<42} {'Company':<38} {'Experience':<14} Posted",
        f"{'-' * 8} {'-' * 42} {'-' * 38} {'-' * 14} {'-' * 10}",
    ]
    category_order = {name: index for index, name in enumerate(
        ("ml", "ai", "data_science", "data", "sde", "robotics", "other")
    )}
    jobs = sorted(
        jobs,
        key=lambda job: (
            category_order.get(role_category(job), 99),
            -(job_posted_timestamp(job) or 0),
            str(job.get("company_name", "")).lower(),
        ),
    )
    previous_category = None
    for job in jobs:
        category = html.escape(role_category(job))
        role = html.escape(str(job.get("title", "Untitled role")))
        company = html.escape(display_company_name(job.get("company_name", "Unknown company")))
        experience = html.escape(experience_summary(job))
        posted = html.escape(posted_label(job))
        url = html.escape(str(job.get("url", "")), quote=True)
        text_category = plain_text(role_category(job))[:8]
        text_role = plain_text(str(job.get("title", "Untitled role")))[:42]
        text_company = display_company_name(job.get("company_name", "Unknown company"))[:38]
        text_experience = plain_text(experience_summary(job))[:14]
        text_posted = plain_text(posted_label(job))
        text_rows.append(
            f"{text_category:<8} {text_role:<42} {text_company:<38} {text_experience:<14} {text_posted}"
        )
        previous_category = category
        rows.append(
            "<tr>"
            "<td style=\"padding:10px 8px;border-bottom:1px solid #e5e7eb;vertical-align:top;\">{}</td>"
            "<td style=\"padding:10px 8px;border-bottom:1px solid #e5e7eb;vertical-align:top;\"><strong><a href=\"{}\">{}</a></strong></td>"
            "<td style=\"padding:10px 8px;border-bottom:1px solid #e5e7eb;vertical-align:top;\">{}</td>"
            "<td style=\"padding:10px 8px;border-bottom:1px solid #e5e7eb;vertical-align:top;\">{}</td>"
            "<td style=\"padding:10px 8px;border-bottom:1px solid #e5e7eb;vertical-align:top;\">{}</td>"
            "</tr>".format(
                category,
                url,
                role,
                company,
                experience,
                posted,
            )
        )
    html_body = (
        "<div style=\"font-family:Arial,sans-serif;line-height:1.4;max-width:720px;margin:0 auto;\">"
        "<h2 style=\"margin:0 0 12px 0;\">New matching jobs</h2>"
        "<table role=\"presentation\" cellpadding=\"0\" cellspacing=\"0\" style=\"width:100%;border-collapse:collapse;table-layout:fixed;\">"
        "<thead><tr>"
        "<th align=\"left\" style=\"padding:8px;border-bottom:2px solid #111827;width:12%;\">Cat</th>"
        "<th align=\"left\" style=\"padding:8px;border-bottom:2px solid #111827;width:34%;\">Role</th>"
        "<th align=\"left\" style=\"padding:8px;border-bottom:2px solid #111827;width:22%;\">Company</th>"
        "<th align=\"left\" style=\"padding:8px;border-bottom:2px solid #111827;width:18%;\">Experience</th>"
        "<th align=\"left\" style=\"padding:8px;border-bottom:2px solid #111827;width:14%;\">Posted</th>"
        "</tr></thead>"
        "<tbody>"
        + "".join(rows)
        + "</tbody></table></div>"
    )
    text_body = "\n".join(text_rows)
    idempotency_seed = "|".join(sorted(stable_id(job) for job in jobs))
    if subject.startswith("Digest:"):
        idempotency_seed = f"{idempotency_seed}|{int(time.time())}"
    idempotency_key = hashlib.sha256(idempotency_seed.encode()).hexdigest()
    deliver_email(subject, text_body, html_body, idempotency_key)


def record_metrics(
    connection: sqlite3.Connection,
    run_at: int,
    source: str,
    jobs: list[dict],
    new_jobs: int = 0,
    failures: int = 0,
) -> None:
    rejections = Counter(rejection_reason(job, run_at) for job in jobs)
    connection.execute(
        "INSERT INTO run_metrics VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            run_at,
            source,
            len(jobs),
            rejections.get("matched", 0),
            new_jobs,
            failures,
            json.dumps(rejections, sort_keys=True),
        ),
    )


def health_report(connection: sqlite3.Connection, now: int) -> tuple[str, str, str]:
    since = now - HEALTH_REPORT_INTERVAL_SECONDS
    rows = connection.execute(
        "SELECT source, fetched, matched, new_jobs, failures, rejections "
        "FROM run_metrics WHERE run_at >= ?",
        (since,),
    ).fetchall()
    totals = Counter()
    rejections = Counter()
    failures_by_source = Counter()
    sources = set()
    for source, fetched, matched_count, new_count, failures, reasons in rows:
        if source != "notifications":
            sources.add(source)
        totals.update({
            "fetched": fetched,
            "matched": matched_count,
            "new": new_count,
            "failures": failures,
        })
        if failures:
            failures_by_source[source] += failures
        rejections.update(json.loads(reasons))
    subject = f"Job Watcher daily health: {totals['new']} alerts"
    summary = [
        "Job Watcher ran during the last 24 hours.",
        f"Sources checked: {len(sources)}",
        f"Jobs inspected: {totals['fetched']}",
        f"Jobs matching filters: {totals['matched']}",
        f"New jobs emailed: {totals['new']}",
        f"Source failures: {totals['failures']}",
        "",
        "Failures by source:",
    ]
    summary.extend(
        f"- {source}: {count}"
        for source, count in failures_by_source.most_common()
    )
    if not failures_by_source:
        summary.append("- none")
    summary.extend(["", "Filter outcomes:"])
    summary.extend(f"- {key}: {value}" for key, value in rejections.most_common())
    text_body = "\n".join(summary)
    html_body = "<div style=\"font-family:Arial,sans-serif\"><h2>Job Watcher health</h2>" + "".join(
        f"<p style=\"margin:4px 0\">{html.escape(line)}</p>" for line in summary
    ) + "</div>"
    return subject, text_body, html_body


def send_health_report_if_due(
    connection: sqlite3.Connection, now: int, force: bool = False
) -> bool:
    row = connection.execute(
        "SELECT last_checked FROM source_checks WHERE source = 'health_report'"
    ).fetchone()
    if not force and row and now - int(row[0]) < HEALTH_REPORT_INTERVAL_SECONDS:
        return False
    subject, text_body, html_body = health_report(connection, now)
    deliver_email(subject, text_body, html_body, f"health-{now // HEALTH_REPORT_INTERVAL_SECONDS}")
    connection.execute(
        "INSERT INTO source_checks(source, last_checked) VALUES ('health_report', ?) "
        "ON CONFLICT(source) DO UPDATE SET last_checked=excluded.last_checked",
        (now,),
    )
    return True


def source_candidates(
    connection: sqlite3.Connection, source_key: str, jobs: list[dict]
) -> tuple[list[dict], bool]:
    if source_key.startswith("workable:"):
        observed = {
            row[0] for row in connection.execute(
                "SELECT job_id FROM observed_source_jobs WHERE source = ?",
                (source_key,),
            )
        }
        job_ids = {stable_id(job) for job in jobs}
        if not observed:
            connection.executemany(
                "INSERT OR IGNORE INTO observed_source_jobs(source, job_id) VALUES (?, ?)",
                [(source_key, job_id) for job_id in job_ids],
            )
            connection.execute(
                "INSERT OR IGNORE INTO initialized_boards(board_key) VALUES (?)",
                (source_key,),
            )
            return first_poll_alerts(connection, [job for job in jobs if matches(job)]), True
        detected_at = int(time.time())
        for job in jobs:
            if stable_id(job) not in observed:
                job["detected_at"] = detected_at
                if job.get("posted_at") and DATE_ONLY_RE.match(str(job["posted_at"]).strip()):
                    job["posted_precision"] = "date"
        connection.executemany(
            "INSERT OR IGNORE INTO observed_source_jobs(source, job_id) VALUES (?, ?)",
            [(source_key, job_id) for job_id in job_ids],
        )
    matching = [job for job in jobs if matches(job)]
    initialized = connection.execute(
        "SELECT 1 FROM initialized_boards WHERE board_key = ?", (source_key,)
    ).fetchone()
    if not initialized:
        alerts = first_poll_alerts(connection, matching)
        record_jobs(connection, [job for job in matching if job not in alerts])
        connection.execute(
            "INSERT OR IGNORE INTO initialized_boards(board_key) VALUES (?)", (source_key,)
        )
        return alerts, True
    return [job for job in matching if not job_seen(connection, job)], False


def first_poll_alerts(connection: sqlite3.Connection, matching: list[dict]) -> list[dict]:
    """The first poll of a board records what is already open without mailing it, so
    a new board does not flood the inbox. Matching jobs the source itself dates within
    the last day are the exception: they are as new as anything a later poll would
    find (on 2026-11-26 a newly harvested board swallowed two Ayo Semiconductor ML roles
    this way). A job known only as "first seen now" does not count."""
    now = int(time.time())
    return [
        job for job in matching
        if job.get("posted_precision") != "unknown"
        and in_alert_window(parse_job_datetime(job.get("posted_at")), now)
        and not job_seen(connection, job)
    ]

DIGEST_TITLE_TERMS = [
    "software engineer",
    "software developer",
    "backend engineer",
    "frontend engineer",
    "full stack engineer",
    "full-stack engineer",
    "data engineer",
    "machine learning engineer",
    "ml engineer",
    "ai engineer",
    "platform engineer",
    "cloud engineer",
    "infrastructure engineer",
    "systems engineer",
    "site reliability engineer",
    "sre",
    "devops engineer",
    "security engineer",
    "application engineer",
    "new grad",
    "university graduate",
    "early career",
    "entry level",
    "associate engineer",
    "software engineer i",
    "software developer i",
]

DIGEST_BLOCKED_TITLE_TERMS = [
    "senior",
    "sr.",
    "sr ",
    "staff",
    "principal",
    "lead",
    "manager",
    "director",
    "architect",
    "intern",
    "internship",
    "co-op",
    "coop",
    "student",
    "phd",
    "postdoc",
    "founding engineer",
    "head of",
    "vp ",
    "recruiter",
    "customer experience",
    "customer support",
    "business development",
    "sales",
    "finance",
    "coordinator",
    "associate, finance",
    "finance associate",
    "analyst",
    "production support",
    "independent consultant",
    "w2 position",
]



US_STATE_TERMS = [
    "united states", "usa", "u.s.", "us remote", "remote us", "remote, us",
    "new york", "ny", "california", "ca", "san francisco", "sf", "bay area",
    "seattle", "wa", "washington", "boston", "ma", "massachusetts",
    "austin", "tx", "texas", "dallas", "houston", "chicago", "il",
    "illinois", "atlanta", "ga", "georgia", "denver", "co", "colorado",
    "los angeles", "la", "san diego", "palo alto", "sunnyvale",
    "mountain view", "santa clara", "san jose", "cupertino",
    "miami", "fl", "florida", "phoenix", "az", "arizona",
    "portland", "or", "oregon", "raleigh", "nc", "north carolina",
    "charlotte", "nashville", "tn", "tennessee", "salt lake city", "utah",
    "arlington", "virginia", "va", "washington dc", "dc",
]

NON_US_LOCATION_TERMS = [
    "canada", "toronto", "vancouver", "montreal", "ontario",
    "united kingdom", "uk", "london", "england", "scotland", "ireland",
    "europe", "emea", "eu ", "european union", "germany", "berlin", "munich",
    "france", "paris", "spain", "madrid", "barcelona", "netherlands",
    "amsterdam", "poland", "warsaw", "sweden", "stockholm",
    "india", "bangalore", "bengaluru", "hyderabad", "pune", "mumbai",
    "delhi", "gurgaon", "noida", "chennai",
    "korea", "south korea", "seoul", "대한민국", "채용관심등록",
    "japan", "tokyo", "singapore", "australia", "sydney", "melbourne",
    "new zealand", "mexico", "brazil", "argentina", "latin america",
    "latam", "israel", "tel aviv", "dubai", "uae",
]


def digest_is_us_location(job: dict) -> bool:
    locations = job.get("locations") or []
    location_text = " ".join(str(value) for value in locations).lower()
    title = str(job.get("title", "")).lower()
    description = str(job.get("description", "")).lower()
    combined = f"{title} {location_text} {description}"

    if any(term in combined for term in NON_US_LOCATION_TERMS):
        return False

    if any(term in location_text for term in US_STATE_TERMS):
        return True

    # Allow plain remote only when no non-US signal exists.
    if location_text.strip() in {"remote", "remote - us", "remote us", "remote, us"}:
        return True

    return False



SPONSORSHIP_RISK_COMPANIES = {
    "andurilindustries",
    "anduril industries",
    "spacex",
    "wyetechllc",
    "wyetech",
    "syncreon consulting",
}

SPONSORSHIP_RISK_TITLE_TERMS = [
    "public sector",
    "federal",
    "defense",
    "dod",
    "clearance",
    "security clearance",
    "itar",
    "export control",
    "anti-tamper",
    "classified",
    "intelligence systems",
    "sentry tower",
    "surveillance tower",
]


def has_sponsorship_risk(job: dict) -> bool:
    title = plain_text(str(job.get("title", ""))).lower()
    company = plain_text(str(job.get("company_name", ""))).lower()
    description = plain_text(str(job.get("description", ""))).lower()
    combined = f"{title} {company} {description}"

    if company in SPONSORSHIP_RISK_COMPANIES:
        return True

    if any(term in combined for term in SPONSORSHIP_RISK_TITLE_TERMS):
        return True

    return False



def digest_has_real_recent_posted_time(job: dict, now: int | None = None) -> bool:
    current_time = int(time.time()) if now is None else now

    # Use real posting/publishing fields only.
    # Do not use updated_at here, because old jobs can be edited/reindexed months later.
    timestamp_fields = [
        "posted_at",
        "published_at",
        "publishedAt",
        "created_at",
        "createdAt",
    ]

    for field in timestamp_fields:
        value = job.get(field)
        if value and source_timestamp_is_recent(value, current_time):
            return True

    return False


def digest_match(job: dict) -> bool:
    title = str(job.get("title", "")).lower()
    description = str(job.get("description", ""))
    locations = " ".join(str(value) for value in job.get("locations", []))

    if not job.get("active", True) or job.get("is_visible") is False:
        return False
    if not job_is_recent(job):
        return False
    if not digest_is_us_location(job):
        return False
    if rejection_reason(job) in {"outside_us", "citizenship_requirement"}:
        return False
    if has_sponsorship_risk(job):
        return False
    if asks_for_too_much_experience(f"{title} {description}"):
        return False
    if any(term in title for term in DIGEST_BLOCKED_TITLE_TERMS):
        return False
    if "korea" in locations.lower() or "대한민국" in locations.lower():
        return False

    engineering_terms = [
        "software engineer",
        "software developer",
        "backend engineer",
        "frontend engineer",
        "full stack engineer",
        "full-stack engineer",
        "data engineer",
        "machine learning engineer",
        "ml engineer",
        "ai engineer",
        "platform engineer",
        "cloud engineer",
        "infrastructure engineer",
        "systems engineer",
        "site reliability engineer",
        "sre",
        "devops engineer",
        "security engineer",
        "application engineer",
        "robotics software engineer",
        "flight software",
        "embedded",
    ]

    return any(term in title for term in engineering_terms)


def select_digest_boards(connection: sqlite3.Connection, boards: list[dict]) -> list[dict]:
    failing = {
        row[0]
        for row in connection.execute(
            "SELECT board_key FROM board_stats WHERE failure_count >= 3"
        )
    }
    selected = []
    for board in boards:
        key = f'{board.get("provider")}:{board.get("slug")}'
        if key not in failing:
            selected.append(board)
    return selected



EXA_SEARCH_QUERIES = [
    'new grad software engineer United States apply careers',
    'software engineer new graduate United States careers',
    'software engineer university graduate United States careers',
    'software engineer early career United States careers',
    'software engineer I United States careers',
    'software engineer 1 United States careers',
    'junior software engineer United States careers',
    'entry level software engineer United States careers',
    'backend engineer new grad United States careers',
    'backend engineer entry level United States careers',
    'platform engineer new grad United States careers',
    'infrastructure engineer new grad United States careers',
    'machine learning engineer new grad United States careers',
    'AI engineer new grad United States careers',
    'data engineer new grad United States careers',
    'systems engineer new grad United States careers',
]

EXA_INCLUDED_DOMAINS = [
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "workdayjobs.com",
    "myworkdayjobs.com",
    "smartrecruiters.com",
    "jobs.lever.co",
    "job-boards.greenhouse.io",
]


def company_from_url(url: str) -> str:
    lowered = url.lower()
    for marker in [
        "job-boards.greenhouse.io/",
        "boards.greenhouse.io/",
        "jobs.lever.co/",
        "jobs.ashbyhq.com/",
        "smartrecruiters.com/",
    ]:
        if marker in lowered:
            tail = lowered.split(marker, 1)[1]
            company = tail.split("/", 1)[0]
            return display_company_name(company)
    return "Unknown company"


def fetch_exa_jobs(now: int) -> list[dict]:
    if os.environ.get("EXA_ENABLED") != "1":
        return []

    api_key = os.environ.get("EXA_API_KEY")
    if not api_key:
        return []

    start_date = datetime.fromtimestamp(
        now - MAX_JOB_AGE_SECONDS,
        tz=timezone.utc,
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    normalized = []
    seen_urls = set()
    raw_count = 0

    for query in EXA_SEARCH_QUERIES:
        payload = json.dumps({
            "query": query,
            "type": "auto",
            "numResults": 30,
            "userLocation": "US",
            "contents": {
                "text": {
                    "maxCharacters": 3000
                },
                "highlights": True
            }
        }).encode()

        request = urllib.request.Request(
            "https://api.exa.ai/search",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "User-Agent": "personal-new-grad-job-watcher/1.0",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode())
        except Exception as exc:
            print(f"Exa source failed query={query!r}: {exc}", file=sys.stderr)
            continue

        results = data.get("results", [])
        raw_count += len(results)

        for item in results:
            url = str(item.get("url", "")).strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)

            title = plain_text(str(item.get("title", "") or "Untitled role"))
            text_content = plain_text(str(item.get("text", "") or ""))
            highlights = " ".join(
                plain_text(str(value))
                for value in item.get("highlights", []) or []
            )
            description = " ".join(part for part in [title, highlights, text_content] if part)

            published = item.get("publishedDate") or item.get("published_date")

            # Be strict for Exa: if Exa does not provide a real published date,
            # do not pretend the job is new. This prevents 3-6 month old roles
            # from entering the 24-hour digest.
            if not published:
                continue

            if not source_timestamp_is_recent(published, now):
                continue

            normalized.append({
                "id": f"exa:{hashlib.sha256(url.encode()).hexdigest()[:16]}",
                "source": "exa",
                "title": title,
                "company_name": company_from_url(url),
                "locations": ["United States"],
                "url": url,
                "description": description,
                "posted_at": published,
                "active": True,
                "is_visible": True,
            })

    return normalized


def send_digest(connection: sqlite3.Connection, boards: list[dict], feeds: list[dict]) -> None:
    checked_at = int(time.time())
    digest_boards = select_digest_boards(connection, boards)

    direct_results, failed_boards = fetch_direct_batch(digest_boards)
    aggregator_results = fetch_due_aggregators(connection, checked_at)
    feed_results, failed_feeds = fetch_due_feeds(connection, feeds, checked_at)
    exa_results = fetch_exa_jobs(checked_at)

    all_jobs = []
    for _, jobs in direct_results:
        all_jobs.extend(jobs)
    for _, jobs in aggregator_results:
        all_jobs.extend(jobs)
    for _, jobs in feed_results:
        all_jobs.extend(jobs)
    all_jobs.extend(exa_results)

    strict_rejections = Counter(rejection_reason(job, checked_at) for job in all_jobs)
    digest_matches = [job for job in all_jobs if digest_match(job)]

    print("Strict filter outcomes:")
    for reason, count in strict_rejections.most_common():
        print(f"- {reason}: {count}")
    print(f"Broader digest matches: {len(digest_matches)}")

    candidates = digest_matches

    unique_jobs = []
    seen_keys = set()
    for job in sorted(
        candidates,
        key=lambda item: job_posted_timestamp(item) or 0,
        reverse=True,
    ):
        title_key = plain_text(str(job.get("title", ""))).lower().strip()
        company_key = plain_text(str(job.get("company_name", ""))).lower().strip()

        # Deduplicate primarily by title + company.
        # Location-level dedupe caused repeated multi-city postings like Speechify/Anduril.
        key = f"{title_key}|{company_key}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        unique_jobs.append(job)

    digest_jobs = unique_jobs
    if not digest_jobs:
        print(
            f"Digest found 0 matching jobs; checked {len(direct_results)} ATS boards, "
            f"failed {len(failed_boards)}, aggregators {len(aggregator_results)}, "
            f"feeds {len(feed_results)}, exa {len(exa_results)}."
        )
        return

    send_email(digest_jobs, subject_prefix="Digest: ")
    print(
        f"Digest emailed {len(digest_jobs)} matching jobs; checked {len(direct_results)} ATS boards, "
        f"failed {len(failed_boards)}, aggregators {len(aggregator_results)}, "
        f"feeds {len(feed_results)}, exa {len(exa_results)}."
    )


def main() -> int:
    if "--test-push" in sys.argv:
        send_push([{
            "id": f"push-test-{time.time_ns()}",
            "title": "Push test: you will get alerts like this",
            "company_name": "Job Watcher",
            "locations": ["United States"],
            "url": "https://github.com/Abhayrkhot/job-watcher",
            "posted_at": int(time.time()),
        }])
        print("Push notification sent" if os.environ.get("JOB_WATCHER_NTFY_TOPIC")
              else "JOB_WATCHER_NTFY_TOPIC is not set")
        return 0
    if "--test-email" in sys.argv:
        send_email([{
            "id": f"delivery-test-{time.time_ns()}",
            "title": "Job Watcher Delivery Test",
            "company_name": "Job Watcher",
            "locations": ["United States / Remote"],
            "url": "https://developers.greenhouse.io/job-board",
        }])
        print("Test email accepted by the email provider")
        return 0
    boards = load_boards()
    feeds = load_feeds()
    if not boards:
        raise RuntimeError("No approved ATS boards are configured")
    with connect_db() as connection:
        checked_at = int(time.time())
        if "--health-report" in sys.argv:
            send_health_report_if_due(connection, checked_at, force=True)
            print("Health report accepted by the email provider")
            return 0
        if "--digest" in sys.argv:
            send_digest(connection, boards, feeds)
            return 0
        heartbeat, last_run = heartbeat_message(connection, checked_at)
        print(heartbeat)
        if last_run is not None and checked_at - last_run > HEARTBEAT_GRACE_SECONDS:
            print(
                f"job-watcher: missed at least one 5-minute run; gap={checked_at - last_run}s",
                file=sys.stderr,
            )
        if not wait_for_network():
            print(
                "job-watcher: network unavailable; skipped this run without "
                "touching board state",
                file=sys.stderr,
            )
            return 0
        due_boards = prepare_boards(
            connection, select_due_boards(connection, boards, checked_at)
        )
        direct_results, failed_boards = fetch_direct_batch(due_boards)
        missing_boards = [
            board for board, exc in failed_boards if is_missing_board_error(exc)
        ]
        unreachable_boards = [
            board for board, exc in failed_boards if is_network_error(exc)
        ]
        transient_boards = [
            board for board, exc in failed_boards if is_transient_http_error(exc)
        ]
        broken_boards = [
            board for board, exc in failed_boards
            if not is_missing_board_error(exc) and not is_network_error(exc)
            and not is_transient_http_error(exc)
        ]
        outage = network_outage(len(direct_results), len(unreachable_boards))
        if outage:
            # Aggregators and feeds would fail too and burn their polling slot.
            print(
                f"job-watcher: {len(unreachable_boards)} of {len(due_boards)} boards "
                "unreachable; treating it as a network outage and keeping them due",
                file=sys.stderr,
            )
            aggregator_results, feed_results, failed_feeds = [], [], []
        else:
            aggregator_results = fetch_due_aggregators(connection, checked_at)
            aggregator_results += fetch_simplify(connection, boards, checked_at, BOARDS_PATH)
            aggregator_results += fetch_jobright(connection, boards, checked_at, BOARDS_PATH)
            fetch_getro(connection, load_boards(), checked_at, BOARDS_PATH)
            fetch_yc_directory(connection, load_boards(), checked_at, BOARDS_PATH)
            fetch_hn_hiring(connection, load_boards(), checked_at, BOARDS_PATH)
            feed_results, failed_feeds = fetch_due_feeds(connection, feeds, checked_at)
        candidates = []
        initialized_count = 0
        metric_jobs: dict[str, list[dict]] = {}
        metric_failures = Counter(
            f'ats:{board["provider"]}' for board, _ in failed_boards
        )
        not_modified = 0
        for board, direct_jobs in direct_results:
            if board.get("_not_modified"):
                record_board_checked(connection, board, checked_at)
                not_modified += 1
                continue
            board_key = f'{board["provider"]}:{board["slug"]}'
            metric_jobs.setdefault(f'ats:{board["provider"]}', []).extend(direct_jobs)
            # A new posting whose details were deferred counts as relevant, so the
            # board is polled again on the next run rather than in 20 minutes.
            relevant_count = sum(1 for job in direct_jobs if potential_match(job)) + int(
                board.get("_pending_details") or 0)
            match_count = sum(1 for job in direct_jobs if matches(job))
            record_board_success(
                connection, board, relevant_count, match_count, checked_at
            )
            remember_listed_ids(connection, board)
            remember_etag(connection, board)
            new_candidates, was_initialized = source_candidates(
                connection, board_key, direct_jobs
            )
            candidates.extend(new_candidates)
            initialized_count += int(was_initialized)
        for board in broken_boards:
            record_board_failure(connection, board, checked_at)
        # Boards that were throttled or deferred (429, a busy Workday host, 502/503/504,
        # a maintenance page) were not read, so they stay due and the next run tries
        # them again, instead of waiting their 20 to 40 minute interval.
        if not outage:
            for board in unreachable_boards:
                record_board_unreachable(connection, board, checked_at)
        moved_count = 0
        for old_board, new_board in find_board_migrations(missing_boards):
            if new_board is None:
                record_board_failure(connection, old_board, checked_at)
                continue
            apply_board_migration(connection, old_board, new_board, BOARDS_PATH)
            moved_count += 1
            print(
                f'Board moved: {new_board["migrated_from"]} -> '
                f'{new_board["provider"]}:{new_board["slug"]}'
            )
        for source, jobs in aggregator_results:
            metric_jobs.setdefault(f"aggregator:{source}", []).extend(jobs)
            new_candidates, was_initialized = source_candidates(
                connection, f"aggregator:{source}", jobs
            )
            candidates.extend(new_candidates)
            initialized_count += int(was_initialized)
        for source, jobs in feed_results:
            metric_jobs.setdefault(source, []).extend(jobs)
            new_candidates, was_initialized = source_candidates(connection, source, jobs)
            candidates.extend(new_candidates)
            initialized_count += int(was_initialized)
        metric_failures.update(failed_feeds)

        new_jobs = []
        candidate_keys = set()
        for job in candidates:
            key = canonical_url(job) or stable_id(job)
            if key not in candidate_keys:
                candidate_keys.add(key)
                new_jobs.append(job)
        if new_jobs and "--initialize" not in sys.argv:
            send_push(new_jobs)
            send_email(new_jobs)
        record_jobs(connection, new_jobs)
        for source, jobs in metric_jobs.items():
            record_metrics(
                connection,
                checked_at,
                source,
                jobs,
                failures=metric_failures.pop(source, 0),
            )
        for source, failure_count in metric_failures.items():
            record_metrics(connection, checked_at, source, [], failures=failure_count)
        record_metrics(
            connection,
            checked_at,
            "notifications",
            [],
            new_jobs=len(new_jobs) if "--initialize" not in sys.argv else 0,
        )
        connection.execute(
            "DELETE FROM run_metrics WHERE run_at < ?",
            (checked_at - 7 * HEALTH_REPORT_INTERVAL_SECONDS,),
        )
        record_heartbeat(connection, checked_at)
        if "--initialize" not in sys.argv:
            try:
                send_health_report_if_due(connection, checked_at)
            except Exception as exc:
                print(f"Health report failed: {exc}", file=sys.stderr)
    print(
        f"Selected {len(due_boards)} ATS boards; checked {len(direct_results)} "
        f"({not_modified} unchanged); "
        f"failed {len(failed_boards)} (unreachable {len(unreachable_boards)}"
        f"{', outage' if outage else ''}; deferred {len(transient_boards)}; moved {moved_count}); "
        f"aggregators {len(aggregator_results)}; "
        f"feeds {len(feed_results)} (failed {len(failed_feeds)}); "
        f"initialized {initialized_count}; recorded {len(new_jobs)} new matching jobs"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"job-watcher: {exc}", file=sys.stderr)
        raise SystemExit(1)
