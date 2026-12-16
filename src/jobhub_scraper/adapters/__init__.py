from .base import JobAdapter
from .career_jsonld import CareerJsonLdAdapter
from .dealls import DeallsAdapter
from .glints import GlintsAdapter
from .jobstreet import JobStreetAdapter
from .kalibrr import KalibrrAdapter
from .karirhub import KarirhubAdapter
from .lokerid import LokerIdAdapter
from .techinasia import TechInAsiaAdapter
from .workday import WorkdayAdapter
from .wwr import WeWorkRemotelyAdapter

__all__ = [
    "JobAdapter",
    "WeWorkRemotelyAdapter",
    "WorkdayAdapter",
    "KalibrrAdapter",
    "DeallsAdapter",
    "GlintsAdapter",
    "TechInAsiaAdapter",
    "JobStreetAdapter",
    "KarirhubAdapter",
    "LokerIdAdapter",
    "CareerJsonLdAdapter",
]
