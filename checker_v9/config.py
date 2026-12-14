"""All tunable settings, read from environment variables at call time."""
import os


def _b(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


class Settings:
    @property
    def anthropic_api_key(self) -> str:
        return os.getenv("ANTHROPIC_API_KEY", "")

    @property
    def model(self) -> str:
        return os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

    @property
    def webhook_secret(self) -> str:
        return os.getenv("WEBHOOK_SECRET", "")

    @property
    def callback_url(self) -> str:
        return os.getenv("CALLBACK_URL", "")

    @property
    def callback_secret(self) -> str:
        return os.getenv("CALLBACK_SECRET", "")

    @property
    def data_dir(self) -> str:
        return os.getenv("DATA_DIR", "./data")

    # ---- Business rules (Big Think Capital) ----
    @property
    def min_avg_deposits(self) -> float:
        return float(os.getenv("MIN_AVG_MONTHLY_DEPOSITS", "5000"))

    @property
    def max_avg_negative_days(self) -> float:
        return float(os.getenv("MAX_AVG_NEGATIVE_DAYS", "15"))

    @property
    def grace_last_day(self) -> int:
        """Day of month that is the last grace day; the window advances the next day."""
        return int(os.getenv("GRACE_LAST_DAY", "5"))

    @property
    def require_pdf(self) -> bool:
        """Photos/screenshots are not accepted; applicant is asked for bank PDFs."""
        return _b("REQUIRE_PDF", "true")

    @property
    def max_missing_days(self) -> int:
        """A required month missing at most this many days is taken as supplied and the merchant is not asked
        for the missing days, unless those days are the only thing that could turn a decline into an approval.
        A whole missing month is never waived. 0 = strict (every gap is requested)."""
        return int(os.getenv("MAX_MISSING_DAYS", "7"))

    @property
    def judge(self) -> bool:
        """true (default): grey-area packs get a reviewer-style judgement on which account is the
        business's and whether it is acceptable. Clean packs and all the math stay rule-based."""
        return _b("JUDGE", "true")

    @property
    def judge_model(self) -> str:
        return os.getenv("JUDGE_MODEL", "")

    @property
    def policy_file(self) -> str:
        """Path to a plain-English policy to use instead of app/policy.md."""
        return os.getenv("POLICY_FILE", "")

    @property
    def name_word_match(self) -> bool:
        """Josh's name policy: the account is accepted when the application name and the bank's printed
        name share a word (or a close misspelling of one). People mistype their own business names."""
        return _b("NAME_WORD_MATCH", "true")

    @property
    def name_word_match_generic(self) -> bool:
        """false (default): the shared word must be distinctive ("Sherrill", "Maharaj"), not an industry word.
        true: ordinary business words count too, so any two "... Trucking" companies match each other."""
        return _b("NAME_WORD_MATCH_GENERIC", "false")

    @property
    def hold_unclear_names(self) -> bool:
        """true: a complete, passing pack whose account name is unclear waits for a person.
        false (default): the merchant is told which name the statements show and asked to fix it."""
        return _b("HOLD_UNCLEAR_NAMES", "false")

    @property
    def name_mismatch_policy(self) -> str:
        """What to do when the bank's printed name is close to the application name but not identical
        (a one- or two-letter difference). 'accept' = treat as the same business and note it;
        'confirm' = ask the merchant to confirm the correct business name first."""
        return os.getenv("NAME_MISMATCH_POLICY", "accept").strip().lower()

    @property
    def account_selection(self) -> str:
        """When several accounts belong to the business: 'primary' prefers the one the bank labels
        as the primary account; 'best' ignores that label and takes the most complete / highest deposits."""
        return os.getenv("ACCOUNT_SELECTION", "primary").strip().lower()

    @property
    def name_match_threshold(self) -> int:
        return int(os.getenv("NAME_MATCH_THRESHOLD", "85"))

    # ---- Runtime ----
    @property
    def max_file_mb(self) -> int:
        return int(os.getenv("MAX_FILE_MB", "40"))

    @property
    def chunk_pages(self) -> int:
        return int(os.getenv("CHUNK_PAGES", "12"))

    @property
    def workers(self) -> int:
        return int(os.getenv("WORKERS", "2"))

    @property
    def read_concurrency(self) -> int:
        """How many files of one pack are read at the same time (1 = one by one)."""
        return int(os.getenv("READ_CONCURRENCY", "4"))

    @property
    def wait_timeout(self) -> int:
        return int(os.getenv("WAIT_TIMEOUT_SECONDS", "25"))

    @property
    def public_url(self) -> str:
        """This service's own address (https://...). Needed to put review links in results."""
        return os.getenv("PUBLIC_URL", "")

    @property
    def review_password(self) -> str:
        """Password for the /review portal. The portal is off until this is set."""
        return os.getenv("REVIEW_PASSWORD", "")

    @property
    def reader_retries(self) -> int:
        """Extra automatic attempts when the reader fails for technical reasons, before a person is asked."""
        return int(os.getenv("READER_RETRIES", "2"))

    @property
    def connection_backoff(self) -> float:
        return float(os.getenv("CONNECTION_BACKOFF_SECONDS", "15"))

    @property
    def retry_delay(self) -> float:
        return float(os.getenv("RETRY_DELAY_SECONDS", "45"))

    @property
    def upload_url(self) -> str:
        return os.getenv("UPLOAD_URL", "")


settings = Settings()
