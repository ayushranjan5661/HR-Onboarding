"""Where a candidate is joining from, for the Master Admin dashboard.

Best source first:
  1. the BGV "Current" address row (city and state are their own fields);
  2. any other BGV address row;
  3. the free-text current / permanent address from the CIF, matched against
     the state and major-city names below;
  4. the CIF declaration "Place" (city only).
Anything else counts as "Not given yet". Read-only: nothing is written back.
"""
import re

# Canonical state / union territory name -> spellings seen in addresses.
_STATES = {
    "Andhra Pradesh": ["andhra pradesh", "andhra"],
    "Arunachal Pradesh": ["arunachal pradesh", "arunachal"],
    "Assam": ["assam"],
    "Bihar": ["bihar"],
    "Chhattisgarh": ["chhattisgarh", "chattisgarh"],
    "Goa": ["goa"],
    "Gujarat": ["gujarat"],
    "Haryana": ["haryana"],
    "Himachal Pradesh": ["himachal pradesh", "himachal"],
    "Jharkhand": ["jharkhand"],
    "Karnataka": ["karnataka"],
    "Kerala": ["kerala"],
    "Madhya Pradesh": ["madhya pradesh"],
    "Maharashtra": ["maharashtra"],
    "Manipur": ["manipur"],
    "Meghalaya": ["meghalaya"],
    "Mizoram": ["mizoram"],
    "Nagaland": ["nagaland"],
    "Odisha": ["odisha", "orissa"],
    "Punjab": ["punjab"],
    "Rajasthan": ["rajasthan"],
    "Sikkim": ["sikkim"],
    "Tamil Nadu": ["tamil nadu", "tamilnadu"],
    "Telangana": ["telangana"],
    "Tripura": ["tripura"],
    "Uttar Pradesh": ["uttar pradesh"],
    "Uttarakhand": ["uttarakhand", "uttaranchal"],
    "West Bengal": ["west bengal"],
    "Delhi": ["new delhi", "delhi"],
    "Jammu and Kashmir": ["jammu and kashmir", "jammu & kashmir", "kashmir"],
    "Ladakh": ["ladakh"],
    "Chandigarh": ["chandigarh"],
    "Puducherry": ["puducherry", "pondicherry"],
    "Andaman and Nicobar Islands": ["andaman"],
    "Dadra and Nagar Haveli and Daman and Diu": ["dadra", "daman"],
    "Lakshadweep": ["lakshadweep"],
}

# Canonical city -> (state, spellings). Major cities only; a city not listed
# still shows when it comes from a BGV row or the CIF place.
_CITIES = {
    "Hyderabad": ("Telangana", ["hyderabad", "secunderabad", "hitech city", "gachibowli"]),
    "Warangal": ("Telangana", ["warangal"]),
    "Bengaluru": ("Karnataka", ["bengaluru", "bangalore"]),
    "Mysuru": ("Karnataka", ["mysuru", "mysore"]),
    "Chennai": ("Tamil Nadu", ["chennai", "madras"]),
    "Coimbatore": ("Tamil Nadu", ["coimbatore"]),
    "Madurai": ("Tamil Nadu", ["madurai"]),
    "Mumbai": ("Maharashtra", ["mumbai", "bombay", "navi mumbai", "thane"]),
    "Pune": ("Maharashtra", ["pune", "pimpri", "chinchwad"]),
    "Nagpur": ("Maharashtra", ["nagpur"]),
    "Nashik": ("Maharashtra", ["nashik", "nasik"]),
    "Visakhapatnam": ("Andhra Pradesh", ["visakhapatnam", "vizag", "vishakapatnam"]),
    "Vijayawada": ("Andhra Pradesh", ["vijayawada"]),
    "Guntur": ("Andhra Pradesh", ["guntur"]),
    "Tirupati": ("Andhra Pradesh", ["tirupati"]),
    "Kochi": ("Kerala", ["kochi", "cochin", "ernakulam"]),
    "Thiruvananthapuram": ("Kerala", ["thiruvananthapuram", "trivandrum"]),
    "Kolkata": ("West Bengal", ["kolkata", "calcutta"]),
    "Delhi": ("Delhi", ["new delhi", "delhi"]),
    "Noida": ("Uttar Pradesh", ["noida", "greater noida"]),
    "Ghaziabad": ("Uttar Pradesh", ["ghaziabad"]),
    "Lucknow": ("Uttar Pradesh", ["lucknow"]),
    "Kanpur": ("Uttar Pradesh", ["kanpur"]),
    "Varanasi": ("Uttar Pradesh", ["varanasi", "banaras"]),
    "Gurugram": ("Haryana", ["gurugram", "gurgaon"]),
    "Faridabad": ("Haryana", ["faridabad"]),
    "Ahmedabad": ("Gujarat", ["ahmedabad"]),
    "Surat": ("Gujarat", ["surat"]),
    "Vadodara": ("Gujarat", ["vadodara", "baroda"]),
    "Jaipur": ("Rajasthan", ["jaipur"]),
    "Indore": ("Madhya Pradesh", ["indore"]),
    "Bhopal": ("Madhya Pradesh", ["bhopal"]),
    "Patna": ("Bihar", ["patna"]),
    "Ranchi": ("Jharkhand", ["ranchi"]),
    "Bhubaneswar": ("Odisha", ["bhubaneswar", "bhubaneshwar"]),
    "Raipur": ("Chhattisgarh", ["raipur"]),
    "Guwahati": ("Assam", ["guwahati"]),
    "Dehradun": ("Uttarakhand", ["dehradun"]),
    "Mohali": ("Punjab", ["mohali"]),
    "Ludhiana": ("Punjab", ["ludhiana"]),
    "Chandigarh": ("Chandigarh", ["chandigarh"]),
}


def _pattern(words):
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
                      + r")\b", re.IGNORECASE)


_STATE_RX = [(name, _pattern(words)) for name, words in _STATES.items()]
_CITY_RX = [(name, state, _pattern(words)) for name, (state, words) in _CITIES.items()]
_STATE_BY_ALIAS = {w: name for name, words in _STATES.items() for w in words}
_STATE_BY_ALIAS.update({name.lower(): name for name in _STATES})
_CITY_BY_ALIAS = {w: (name, st) for name, (st, words) in _CITIES.items() for w in words}


def _clean(value):
    value = re.sub(r"\s+", " ", (value or "").strip(" ,.-"))
    return value or None


def canonical_state(value):
    v = _clean(value)
    if not v:
        return None
    return _STATE_BY_ALIAS.get(v.lower()) or v.title()


def canonical_city(value):
    """(city, state or None) for a city typed into a field of its own."""
    v = _clean(value)
    if not v:
        return None, None
    hit = _CITY_BY_ALIAS.get(v.lower())
    return hit if hit else (v.title(), None)


def from_text(text):
    """(city, state) found in a free-text address; either may be None."""
    if not text:
        return None, None
    city = state = None
    for name, st, rx in _CITY_RX:
        if rx.search(text):
            city, state = name, st
            break
    for name, rx in _STATE_RX:
        if rx.search(text):
            state = name
            break
    return city, state


def locate(candidate):
    """(city, state) for a candidate, using the best source available."""
    rows = sorted(candidate.bgv_addresses or [],
                  key=lambda r: 0 if (r.address_type or "").lower() == "current" else 1)
    for r in rows:
        city, city_state = canonical_city(r.city)
        state = canonical_state(r.state) or city_state
        if not (city and state):
            t_city, t_state = from_text(r.full_address)
            city, state = city or t_city, state or t_state
        if city or state:
            return city, state
    profile = candidate.profile
    for text in ((profile.current_address if profile else None),
                 (profile.permanent_address if profile else None)):
        city, state = from_text(text)
        if city or state:
            return city, state
    cif = candidate.cif_details
    if cif and cif.declaration_place:
        return canonical_city(cif.declaration_place)
    return None, None
