"""Initial parameters from specification §12."""

ENCODER_DIM = 384
ENCODER_MAX_TOKENS = 256
DEFAULT_ENCODER_NAME = "paraphrase-multilingual-MiniLM-L12-v2"
FAKE_ENCODER_NAME = "fake-hash-384"
SNIPPET_CHARS = 1000

M_MAX = 10_000
MEMORY_K = 16
MEMORY_COS_TAU = 0.35
MEMORY_TEMPERATURE = 0.07

CONF_THREAD_USER = 0.95
CONF_THREAD_MODEL = 0.6
CONF_PRIOR = 0.15
CONF_PRIOR_V1 = 0.3

# mittente / dominio: c = scale · (1 − exp(−n_eff / n_scale)) · agree
SENDER_CONF_SCALE = 1.0
SENDER_N_SCALE = 2.0
DOMAIN_CONF_SCALE = 0.6
DOMAIN_N_SCALE = 4.0

# prior: sotto questa massa di esemplari forti si usa la gaussiana attorno alle regole
PRIOR_COLD_MASS = 5.0
PRIOR_LAPLACE = 0.5
PRIOR_GAUSS_SIGMA = 0.2
PRIOR_TILT_BETA = 4.0
# prior per tipo di recapito (features.delivery_kind): p = (m_kind + κ·p_tutti) / (n_kind + κ),
# c = CONF_PRIOR + (CONF_PRIOR_KIND_MAX − CONF_PRIOR) · (1 − exp(−n_kind / KIND_N_SCALE)) · max p
PRIOR_KIND_KAPPA = 2.0
KIND_N_SCALE = 8.0
CONF_PRIOR_KIND_MAX = 0.45

WEIGHT_CORR = 1.0
WEIGHT_MANUAL = 1.0
WEIGHT_REPLIED = 0.5
WEIGHT_CONF = 0.2
# Mail left unread in its priority folder for IGNORED_AFTER_DAYS: weak evidence that it
# was not more urgent than written. The only signal that points down.
WEIGHT_IGNORED = 0.2
IGNORED_AFTER_DAYS = 7
CONF_PER_SENDER_WEEK = 3

HALF_LIFE_DAYS = 90.0
OBSERVE_DELAY_HOURS = 24
# One pass classifies at most this many new messages per mailbox.
CYCLE_MAIL_LIMIT = 50
OPEN_EXPIRE_DAYS = 30
SENT_LOOKBACK_DAYS = 90

MODEL_VERSION = "neura-tappa1-dist"
