import datetime
import secrets

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=datetime.datetime.utcnow)
    last_login: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    digest_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    calendar_token: Mapped[str] = mapped_column(
        String, unique=True, default=lambda: secrets.token_urlsafe(24)
    )
    abs_base_url: Mapped[str | None] = mapped_column(String, nullable=True)
    abs_api_key: Mapped[str | None] = mapped_column(String, nullable=True)
    abs_library_id: Mapped[str | None] = mapped_column(String, nullable=True)
    prowlarr_base_url: Mapped[str | None] = mapped_column(String, nullable=True)
    prowlarr_api_key: Mapped[str | None] = mapped_column(String, nullable=True)

    subscriptions: Mapped[list["Subscription"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    book_statuses: Mapped[list["UserBookStatus"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    push_subscriptions: Mapped[list["PushSubscription"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class Series(Base):
    __tablename__ = "series"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    asin: Mapped[str] = mapped_column(String, unique=True, index=True)
    name: Mapped[str] = mapped_column(String)
    url: Mapped[str] = mapped_column(String)
    ended: Mapped[bool] = mapped_column(Boolean, default=False)
    last_checked: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_failure_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    last_failure_reason: Mapped[str | None] = mapped_column(String, nullable=True)

    books: Mapped[list["Book"]] = relationship(
        back_populates="series", cascade="all, delete-orphan", order_by="Book.position"
    )
    subscriptions: Mapped[list["Subscription"]] = relationship(
        back_populates="series", cascade="all, delete-orphan"
    )
    sources: Mapped[list["SeriesSource"]] = relationship(
        back_populates="series",
        cascade="all, delete-orphan",
        order_by="desc(SeriesSource.is_primary), SeriesSource.id",
    )


class SeriesSource(Base):
    __tablename__ = "series_sources"
    __table_args__ = (UniqueConstraint("series_id", "asin"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id", ondelete="CASCADE"), index=True)
    asin: Mapped[str] = mapped_column(String, index=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    url: Mapped[str | None] = mapped_column(String, nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    added_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=datetime.datetime.utcnow)

    series: Mapped["Series"] = relationship(back_populates="sources")


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (UniqueConstraint("user_id", "series_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"), index=True)
    muted: Mapped[bool] = mapped_column(Boolean, default=False)

    user: Mapped["User"] = relationship(back_populates="subscriptions")
    series: Mapped["Series"] = relationship(back_populates="subscriptions")


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    endpoint: Mapped[str] = mapped_column(String, unique=True)
    p256dh: Mapped[str] = mapped_column(String)
    auth: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=datetime.datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="push_subscriptions")


class Book(Base):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"), index=True)
    asin: Mapped[str] = mapped_column(String, index=True)
    title: Mapped[str] = mapped_column(String)
    position: Mapped[float | None] = mapped_column(nullable=True)
    release_date: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    url: Mapped[str] = mapped_column(String)
    cover_image: Mapped[str | None] = mapped_column(String, nullable=True)
    release_day_notified: Mapped[bool] = mapped_column(Boolean, default=False)
    date_announced_notified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=datetime.datetime.utcnow)
    # Revision clock for the calendar feed. Google Calendar drops subscribed
    # updates whose DTSTAMP moved backwards or whose SEQUENCE did not increase.
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=datetime.datetime.utcnow)
    ics_sequence: Mapped[int] = mapped_column(Integer, default=1)

    series: Mapped["Series"] = relationship(back_populates="books")
    editions: Mapped[list["BookEdition"]] = relationship(
        back_populates="book",
        cascade="all, delete-orphan",
        order_by="desc(BookEdition.is_primary), BookEdition.id",
    )
    statuses: Mapped[list["UserBookStatus"]] = relationship(
        back_populates="book",
        cascade="all, delete-orphan",
    )

    @property
    def released(self) -> bool:
        return self.release_date is not None and self.release_date <= datetime.date.today()


class BookEdition(Base):
    """An individual Audible release or edition associated with a series book slot.
    A single series position (e.g. Book 1) can have multiple editions: US release,
    UK release, GraphicAudio/dramatization, Booktrack, or omnibus/box set."""

    __tablename__ = "book_editions"
    __table_args__ = (UniqueConstraint("book_id", "asin"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id", ondelete="CASCADE"), index=True)
    asin: Mapped[str] = mapped_column(String, index=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    sku: Mapped[str | None] = mapped_column(String, nullable=True)
    format_type: Mapped[str | None] = mapped_column(String, nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=datetime.datetime.utcnow)

    book: Mapped["Book"] = relationship(back_populates="editions")


class UserBookStatus(Base):
    """Per-(user, book) external-service facts: is it in this user's Audiobookshelf
    library, and has a download been requested via Prowlarr. Book/Series rows are
    shared across subscribers, but library contents and download requests are not —
    this is the per-user layer over shared Book, the same role Subscription plays
    over shared Series."""

    __tablename__ = "user_book_status"
    __table_args__ = (UniqueConstraint("user_id", "book_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"), index=True)
    in_library: Mapped[bool] = mapped_column(Boolean, default=False)
    matched_asin: Mapped[str | None] = mapped_column(String, nullable=True)
    checked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    requested_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String, nullable=True)
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    acknowledged_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship(back_populates="book_statuses")
    book: Mapped["Book"] = relationship(back_populates="statuses")


class DismissedAbsSeries(Base):
    """Per-user dismissal flag for an Audiobookshelf series on the /import/abs triage view.
    Independent of Series/Subscription/ended/muted so non-subscribed series can be dismissed too."""

    __tablename__ = "dismissed_abs_series"
    __table_args__ = (UniqueConstraint("user_id", "abs_series_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    abs_series_id: Mapped[str] = mapped_column(String, index=True)
    dismissed_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=datetime.datetime.utcnow)
