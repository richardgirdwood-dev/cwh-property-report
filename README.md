# CWH Property Environmental Report

Generates a PDF environmental report for any UK residential property.

## What it includes

- Flood risk (Environment Agency open data: rivers & sea, surface water, Flood Zones 2/3, reservoir extents, recorded flood outlines)
- Radon (live UKHSA data)
- Conservation area & listed building status (Historic England)
- Article 4 directions and tree preservation orders (Planning Data)
- Planning applications at and around the property (PlanIt)
- Coal mining risk and recorded mine entries (Mining Remediation Authority)
- Formal searches triggered by the data (CON29M, EA Product 4, LLC1/CON29)
- EPC rating and building features
- Sales history (Land Registry / Rightmove)
- Nearest railway stations
- Soil type (Cranfield LandIS)
- Local schools, shops, doctors and pubs

## Setup

**Requires Python 3.9+**

```
pip install -r requirements.txt
```

Place `cwh_logo.png` in the same folder as the scripts.

## Run

```
streamlit run streamlit_app.py
```

Then open http://localhost:8501 in your browser.

## Data sources

Environment Agency · UKHSA · Gov.uk EPC Register · Land Registry · OpenStreetMap · LandIS Cranfield · Historic England · Planning Data · Mining Remediation Authority · PlanIt · National Rail

PlanIt asks for a contact address in the User-Agent. It defaults to survey@cwhsurveyors.co.uk; set the `PLANIT_CONTACT` environment variable to change it.
