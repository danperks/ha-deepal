"""The countries the integration offers at login, and the cluster each is homed on.

One table instead of the same facts repeated in several places. To add a country,
add one line here and its code to ``hacs.json``.

The full set below (and which cluster each country is on) was read directly from
Changan's own ``intl-app-auth/api/country/register-list/v2`` endpoint, called once
against each of the six clusters below with no authentication required. Login
itself is still only confirmed end-to-end for the countries marked ``verified=True``.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The default (European) cluster, which also serves Israel.
REGION_EUROPE = "eu"
#: The Singapore cluster behind the "/appgw" gateway prefix (Australia and APAC).
REGION_APAC = "apac"
#: The Mexican cluster ("mx.changanauto.link"), serving Latin America.
REGION_LATAM = "latam"
#: The Gulf cluster ("ae.changanauto.link"), serving the wider Middle East.
REGION_MIDEAST = "mideast"
#: Saudi Arabia's own cluster ("sa.changanauto.link") - not merged into REGION_MIDEAST.
REGION_SAUDI = "saudi"
#: The CIS cluster ("iov.changanauto.ru"). Its register-list only advertises
#: ``loginType: "2"`` (mobile/SMS), unlike every other cluster's "1,2" (email
#: or mobile) - email login may not work for these countries.
REGION_CIS = "cis"


@dataclass(frozen=True)
class Country:
    """One selectable country."""

    code: str
    name: str
    dial_code: str
    region: str
    #: True once someone has logged in from this country with this integration.
    verified: bool = False

    @property
    def label(self) -> str:
        return f"{self.name} (+{self.dial_code})"


# Alphabetical by name (this order is the one shown in the setup picker).
_COUNTRIES = (
    Country("AL", "Albania", "355", REGION_EUROPE),
    Country("AM", "Armenia", "374", REGION_CIS),
    Country("AU", "Australia", "61", REGION_APAC, verified=True),
    Country("AT", "Austria", "43", REGION_EUROPE),
    Country("AZ", "Azerbaijan", "994", REGION_CIS),
    Country("BH", "Bahrain", "973", REGION_MIDEAST),
    Country("BY", "Belarus", "375", REGION_CIS),
    Country("BE", "Belgium", "32", REGION_EUROPE),
    Country("BA", "Bosnia and Herzegovina", "387", REGION_EUROPE),
    Country("BR", "Brazil", "55", REGION_LATAM),
    Country("BG", "Bulgaria", "359", REGION_EUROPE),
    Country("KH", "Cambodia", "855", REGION_APAC),
    Country("CL", "Chile", "56", REGION_LATAM),
    Country("CO", "Colombia", "57", REGION_LATAM),
    Country("CR", "Costa Rica", "506", REGION_LATAM),
    Country("HR", "Croatia", "385", REGION_EUROPE),
    Country("CY", "Cyprus", "357", REGION_EUROPE),
    Country("CZ", "Czechia", "420", REGION_EUROPE),
    Country("DK", "Denmark", "45", REGION_EUROPE),
    Country("EC", "Ecuador", "593", REGION_LATAM),
    Country("EG", "Egypt", "20", REGION_MIDEAST),
    Country("EE", "Estonia", "372", REGION_EUROPE),
    Country("FI", "Finland", "358", REGION_EUROPE),
    Country("FR", "France", "33", REGION_EUROPE),
    Country("DE", "Germany", "49", REGION_EUROPE),
    Country("GR", "Greece", "30", REGION_EUROPE),
    Country("HK", "Hong Kong", "852", REGION_APAC),
    Country("HU", "Hungary", "36", REGION_EUROPE),
    Country("IS", "Iceland", "354", REGION_EUROPE),
    Country("ID", "Indonesia", "62", REGION_APAC),
    Country("IQ", "Iraq", "964", REGION_MIDEAST),
    Country("IE", "Ireland", "353", REGION_EUROPE),
    Country("IL", "Israel", "972", REGION_EUROPE, verified=True),
    Country("IT", "Italy", "39", REGION_EUROPE),
    Country("JO", "Jordan", "962", REGION_MIDEAST),
    Country("KZ", "Kazakhstan", "7", REGION_CIS),
    Country("KW", "Kuwait", "965", REGION_MIDEAST),
    Country("KG", "Kyrgyzstan", "996", REGION_CIS),
    Country("LA", "Laos", "856", REGION_APAC),
    Country("LV", "Latvia", "371", REGION_EUROPE),
    Country("LT", "Lithuania", "370", REGION_EUROPE),
    Country("LU", "Luxembourg", "352", REGION_EUROPE),
    Country("MO", "Macau", "853", REGION_APAC),
    Country("MY", "Malaysia", "60", REGION_APAC),
    Country("MT", "Malta", "356", REGION_EUROPE),
    Country("MX", "Mexico", "52", REGION_LATAM),
    Country("MD", "Moldova", "373", REGION_CIS),
    Country("MN", "Mongolia", "976", REGION_APAC),
    Country("ME", "Montenegro", "382", REGION_EUROPE),
    Country("NP", "Nepal", "977", REGION_APAC),
    Country("NL", "Netherlands", "31", REGION_EUROPE),
    Country("NZ", "New Zealand", "64", REGION_APAC),
    Country("MK", "North Macedonia", "389", REGION_EUROPE),
    Country("NO", "Norway", "47", REGION_EUROPE),
    Country("OM", "Oman", "968", REGION_MIDEAST),
    Country("PK", "Pakistan", "92", REGION_APAC),
    Country("PE", "Peru", "51", REGION_LATAM),
    Country("PH", "Philippines", "63", REGION_APAC),
    Country("PL", "Poland", "48", REGION_EUROPE),
    Country("PT", "Portugal", "351", REGION_EUROPE, verified=True),
    Country("QA", "Qatar", "974", REGION_MIDEAST),
    Country("RO", "Romania", "40", REGION_EUROPE),
    Country("RU", "Russia", "7", REGION_CIS),
    Country("SA", "Saudi Arabia", "966", REGION_SAUDI),
    Country("RS", "Serbia", "381", REGION_EUROPE),
    Country("SG", "Singapore", "65", REGION_APAC),
    Country("SK", "Slovakia", "421", REGION_EUROPE),
    Country("SI", "Slovenia", "386", REGION_EUROPE),
    Country("ES", "Spain", "34", REGION_EUROPE),
    Country("LK", "Sri Lanka", "94", REGION_APAC),
    Country("SE", "Sweden", "46", REGION_EUROPE),
    Country("CH", "Switzerland", "41", REGION_EUROPE),
    Country("TJ", "Tajikistan", "992", REGION_CIS),
    Country("TH", "Thailand", "66", REGION_APAC),
    Country("TR", "Turkey", "90", REGION_EUROPE),
    Country("AE", "United Arab Emirates", "971", REGION_MIDEAST),
    Country("GB", "United Kingdom", "44", REGION_EUROPE, verified=True),
    Country("UZ", "Uzbekistan", "998", REGION_CIS),
    Country("VN", "Vietnam", "84", REGION_APAC),
)

COUNTRIES: dict[str, Country] = {country.code: country for country in _COUNTRIES}
