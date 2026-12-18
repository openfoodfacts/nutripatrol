import hashlib
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from enum import StrEnum, auto
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from fastapi_cache import FastAPICache
from fastapi_cache.backends.inmemory import InMemoryBackend
from openfoodfacts import Flavor
from openfoodfacts.images import generate_image_url
from openfoodfacts.utils import URLBuilder, get_logger
from peewee import JOIN, DoesNotExist, fn
from playhouse.shortcuts import model_to_dict
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.config import settings
from app.flag_extra_data import EXTRA_DATA_MODELS
from app.flag_reasons import (
    BOT_ONLY_REASONS,
    REASONS_BY_TYPE,
    VALID_REASONS,
    IssueType,
    ReasonType,
)
from app.middleware.auth import (
    AuthenticatedUser,
    ModeratorSession,
    UserStatus,
    authenticated_user,
    get_auth_dependency,
    moderator_session,
)
from app.models import (
    FlagModel,
    LabelModel,
    ModeratorActionModel,
    TicketCommentModel,
    TicketLabelModel,
    TicketModel,
    db,
)
from app.moderation_api import off_api_error_handler
from app.moderation_api import router as moderation_router
from app.off_api import (
    OFFAPIError,
    ProductSnapshot,
    fetch_image_upload_metadata,
    fetch_product_snapshot,
    update_product,
)
from app.utils import init_sentry

logger = get_logger(level=settings.log_level.to_int())

description = """
The nutripatrol API is used to report and manage issues with products and images on [Open Food Facts](https://world.openfoodfacts.org/), Open Prices, Open Pet Food Facts, Open Beauty Facts.
We call a report a "**flag**" and a report will be associated with a "**ticket**" if it does not exist for this product or image. Otherwise it will be associated with the existing ticket.

## Flags

A flag containes the following main fields:
- `barcode`: Barcode of the product, if the flag is about a product or a product image. In case of a search issue, this field is null.

- `type`: Type of the issue. It can be `product`, `image` or `search`.
- `url`: URL of the product or of the flagged image.
- `user_id`: Open Food Facts User ID of the flagger.
- `source`: Source of the flag. It can be a user from the mobile app, the web or a flag generated automatically by robotoff.
- `confidence`: Confidence score of the model that generated the flag, this field should only be provided by Robotoff.
- `image_id`: ID of the flagged image, if the ticket type is `image`.
- `flavor`: Flavor (project) associated with the ticket.
- `reason`: Why the content was reported, from the list `GET /reasons` serves. Which reasons make sense depends on the type of the flag -- `wrong_barcode` or `discontinued` for a product, `copyright` or `includes_personal_infos` for an image -- but the API accepts any of them for any type, because the clients differ on that point. `human` and `beauty` belong to Robotoff and are not offered to people. The field is optional.
- `comment`: Comment provided by the user during flagging. This is a free text field.
- `extra_data`: Structured details about the report, whose accepted keys depend on `reason`. `GET /reasons` describes the keys each reason takes.
- `created_at`: Creation datetime of the flag, in UTC. It is stamped by the server when the flag is saved, and is not accepted in the request body.
- `product_revision`: Revision of the Open Food Facts product when the flag was created. Open Food Facts only serves the current revision of a product, so it is captured when the flag is created, and tells a moderator which product version the flagger was looking at. It is null for a search flag, and if Open Food Facts could not be reached.

## Tickets
Automatically created when a flag is created and no ticket exists for the product or image.

A ticket containes the following main fields:
- `barcode`: Barcode of the product, if the ticket is about a product or a product image. In case of a search issue, this field is null.

- `type`: Type of the issue. It can be `product`, `image` or `search`.
- `url`: URL of the product or of the flagged image.
- `status`: Status of the ticket. It can be `open`, `closed-no-issue` (the flagged content was fine as it was), `closed-fixed` (the issue was corrected), or `closed` (closed without recording which of the two it was).
- `image_id`: ID of the flagged image, if the ticket type is `image`.
- `flavor`: Flavor (project) associated with the ticket.
- `image_uploader` and `image_uploaded_at`: Open Food Facts User ID of the user who uploaded the flagged image, and upload date. Open Food Facts loses them once the image is deleted, so they are captured when the ticket is created, and captured again when a moderator closes it if they could not be read then. They are null if the image had already been deleted by then.

## Comments

Moderators can comment on a ticket (`POST /tickets/{ticket_id}/comments`), or comment and close it in one call (`POST /tickets/{ticket_id}/close_with_comment`). A comment is recorded as a moderator action of type `comment`, so it appears in the ticket history; closing with a comment records the comment, then the status change one millisecond later. Comments are visible to the moderators and to the users who flagged the ticket.

## Labels

Moderators sort tickets with labels: `GET /labels` lists them, `POST /labels` creates one (or returns the label that already has the name, whatever its case), and `PATCH /labels/{label_id}` renames or recolors it. Labels cannot be deleted. `POST` and `DELETE /tickets/{ticket_id}/labels/{label_id}` put a label on a ticket or take it off, recorded as `label_added` and `label_removed` moderator actions. `GET /tickets?label=1&label=2` lists the tickets with any of the labels.

Labels are internal to moderation: only moderators see them on tickets, and label changes are left out of the history other users read.

## Moderation actions

Closing a ticket only records what a moderator decided; acting on it means editing Open Food Facts. The `/products/{barcode}/...` endpoints do that server-side, so that a client does not have to know the Open Food Facts endpoints, which flavor a product lives on, or how each of them reports a failure:

- `POST /products/{barcode}/images/delete`: move flagged images to the Open Food Facts trash.
- `POST /products/{barcode}/images/move`: move images to another product, for an image uploaded on the wrong barcode.
- `POST /products/{barcode}/delete`: delete a product page.
- `POST /products/{barcode}/change_barcode`: give a product another barcode.
- `PATCH /products/{barcode}`: edit product fields.
- `POST /products/{barcode}/obsolete`: mark a product as no longer sold, or un-mark it.

They are all performed **on behalf of the moderator**: their Open Food Facts session cookie is forwarded, so Open Food Facts applies its own permission checks and records the edit under their name. They therefore require a session cookie, and cannot be called with the Robotoff bearer token.

## Who sees what

Every endpoint requires an Open Food Facts session. Moderators see everything. Any other logged-in user follows their own reports, and only those:

- `GET /flags` and `GET /flags/{flag_id}`: the flags they raised. Someone else's flag answers `404`, the same as a flag that does not exist.
- `GET /tickets` and `GET /tickets/{ticket_id}`: the tickets one of their flags is attached to. A ticket gathers the flags of everyone who reported the same product or image, so reaching it through one's own flag does not hand over the others: `POST /flags/batch` returns, of a shared ticket, only the caller's own flag.
- `GET /tickets/{ticket_id}/actions`: the moderation history of those tickets, so that a flagger can see what was done about their report.
- `GET /tickets/{ticket_id}/comments`: the comments moderators wrote on those tickets.

Closing a ticket, commenting on it, labelling it, `/labels`, and everything under `/products/{barcode}/...`, stays with the moderators, as do `GET /stats` and `GET /moderator_actions/me`.

"""

app = FastAPI(
    title="nutripatrol",
    description=description,
    contact={
        "name": "The Open Food Facts team",
        "url": "https://world.openfoodfacts.org",
        "email": "contact@openfoodfacts.org",
    },
    license_info={
        "name": " AGPL-3.0",
        "url": "https://www.gnu.org/licenses/agpl-3.0.en.html",
    },
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allow_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
api_v1_router = APIRouter(prefix="/api/v1")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
init_sentry(settings.sentry_dns)


@app.on_event("startup")
async def startup():
    FastAPICache.init(InMemoryBackend(), prefix="nutripatrol-cache")


@app.get("/", response_class=HTMLResponse)
def main_page(request: Request):
    return templates.TemplateResponse(
        "index.html",
        {"request": request},
    )


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return """User-agent: *\nDisallow: /"""


def _get_device_id(request: Request):
    """Get the device ID from the request, or generate one if not provided."""
    device_id = request.query_params.get("device_id")
    if device_id is None:
        device_id = hashlib.sha1(str(request.client.host).encode()).hexdigest()
    return device_id


class TicketStatus(StrEnum):
    open = auto()
    closed = auto()
    # The two outcomes a moderator can record when closing a ticket: the
    # flagged content was fine as it was, or it was and has been corrected.
    # `closed` predates them and is kept for the tickets already stored with
    # it, and for clients that do not tell the two apart.
    closed_no_issue = "closed-no-issue"
    closed_fixed = "closed-fixed"


CLOSED_TICKET_STATUSES = frozenset(
    {
        TicketStatus.closed,
        TicketStatus.closed_no_issue,
        TicketStatus.closed_fixed,
    }
)


class ActionType(StrEnum):
    """What a moderator action did.

    A status change is recorded under the status it set, which is why the
    first four values are the ticket statuses. The others record what was
    done to a ticket without changing its status.
    """

    open = TicketStatus.open.value
    closed = TicketStatus.closed.value
    closed_no_issue = TicketStatus.closed_no_issue.value
    closed_fixed = TicketStatus.closed_fixed.value
    # A moderator commented on the ticket. The comment itself is in
    # `ticket_comments`, linked to the action.
    comment = "comment"
    # A moderator put a label on the ticket, or took it off. The action is
    # linked to the label.
    label_added = "label_added"
    label_removed = "label_removed"


#: The actions only moderators see: labels are internal to moderation.
MODERATOR_ONLY_ACTION_TYPES = (ActionType.label_added, ActionType.label_removed)

#: The colors a label can take, from the MUI palette the frontend draws with.
LabelColor = Literal[
    "default", "primary", "secondary", "error", "info", "success", "warning"
]


class Label(BaseModel):
    id: int = Field(..., description="ID of the label")
    name: str = Field(..., description="Name of the label")
    color: LabelColor | None = Field(None, description="Color of the label")
    created_by: str = Field(
        ..., description="Open Food Facts User ID of the moderator who created it"
    )
    created_at: datetime = Field(..., description="When the label was created")


def _label_as_response(label: LabelModel) -> Label:
    return Label(
        id=label.id,
        name=label.name,
        color=label.color,
        created_by=label.created_by,
        created_at=label.created_at,
    )


class TicketCreate(BaseModel):
    barcode: str | None = Field(
        None,
        description="Barcode of the product, if the ticket is about a product or a product image. "
        "In case of a search issue, this field is null.",
    )
    type: IssueType = Field(..., description="Type of the issue")
    url: str = Field(..., description="URL of the product or of the flagged image")
    status: TicketStatus = Field(
        default=TicketStatus.open, description="Status of the ticket"
    )
    image_id: str | None = Field(
        None,
        description="ID of the flagged image, if the ticket type is `image`",
        examples=["1", "front_fr"],
    )
    flavor: Flavor = Field(
        ..., description="Flavor (project) associated with the ticket"
    )
    created_at: datetime = Field(
        default_factory=datetime.utcnow, description="Creation datetime of the ticket"
    )


class Ticket(TicketCreate):
    id: int = Field(..., description="ID of the ticket")
    image_uploader: str | None = Field(
        None,
        description="Open Food Facts User ID of the user who uploaded the flagged "
        "image. Can be null if the ticket is not about an image, or if the image had "
        "already been deleted by then.",
    )
    image_uploaded_at: datetime | None = Field(
        None, description="Upload datetime of the flagged image"
    )
    comment_count: int = Field(
        0, description="Number of comments moderators wrote on the ticket"
    )
    labels: list[Label] = Field(
        default_factory=list,
        description="Labels moderators put on the ticket. Only moderators see "
        "them: the list is empty for anyone else.",
    )


class SourceType(StrEnum):
    mobile = auto()
    web = auto()
    robotoff = auto()


class FlagBase(BaseModel):
    """The fields a client sends and the API returns alike.

    They are split out of `FlagCreate` because a flag is read back under
    rules it was not necessarily written under. Rows predate the taxonomy --
    four of them still say `"string"` -- and the clients that write them are
    not all ours to deploy. Tightening the input would otherwise make reading
    those rows fail, turning a stricter form into a 500 on `GET /flags`.
    """

    barcode: str | None = Field(
        None,
        description="Barcode of the product, if the flag is about a product or a product image. "
        "In case of a search issue, this field is null.",
    )
    type: IssueType = Field(..., description="Type of the issue")
    url: str = Field(..., description="URL of the product or of the flagged image")
    user_id: str = Field(..., description="Open Food Facts User ID of the flagger")
    source: SourceType = Field(
        ...,
        description="Source of the flag. It can be a user from the mobile app, "
        "the web or a flag generated automatically by robotoff.",
    )
    confidence: float | None = Field(
        None,
        ge=0,
        le=1,
        description="Confidence score of the model that generated the flag, "
        "this field should only be provided by Robotoff.",
    )
    image_id: str | None = Field(
        None,
        min_length=1,
        description="ID of the flagged image",
        examples=["1", "front_fr"],
    )
    flavor: Flavor = Field(
        ..., description="Flavor (project) associated with the ticket"
    )
    # Lenient on purpose, on the way in as well as on the way out: an
    # unknown reason is logged and kept rather than refused, so that a client
    # we cannot deploy with does not start failing the day the list changes.
    # `ReasonType` is what the form offers and what the filters accept.
    reason: str | None = Field(
        None,
        min_length=1,
        description="Why the content was reported, from the list `GET /reasons` "
        "serves. The field is optional.",
        examples=["wrong_barcode"],
    )
    comment: str | None = Field(
        None,
        description="Comment provided by the user during flagging. This is a free text field.",
    )
    extra_data: dict[str, Any] | None = Field(
        None,
        description="Structured details about the report. Which keys are "
        "accepted depends on `reason`, and unknown ones are refused. Every key "
        "is optional: a flag carrying only `reason` and `comment` stays valid. "
        "`GET /reasons` describes the keys each reason takes.",
        examples=[{"correct_barcode": "4335619032118"}],
    )


class FlagCreate(FlagBase):
    # What a flag records about itself -- when it was created, which product
    # revision it was raised on -- is assigned by the server, and a client
    # cannot pass it. Unknown fields are refused rather than dropped, so that
    # trying to (or misspelling `comment`) is an error the caller sees,
    # instead of data quietly going missing.
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_extra_data(self) -> "FlagCreate":
        """Check `extra_data` against the schema its `reason` allows.

        The reason lives outside `extra_data`, and Pydantic cannot
        discriminate a union on a field that is not in it -- so the schema is
        looked up rather than tagged. That also keeps the error about the key
        the caller got wrong, instead of about a union with fifteen branches.
        """
        if self.extra_data is None:
            return self
        if self.reason is None:
            raise ValueError("`extra_data` needs a `reason` to be read against")
        try:
            reason = ReasonType(self.reason)
        except ValueError:
            raise ValueError(
                f"`extra_data` is not accepted for the unknown reason `{self.reason}`"
            ) from None
        # Most reasons have no entry: they take nothing beyond `comment`.
        model = EXTRA_DATA_MODELS.get(reason)
        if model is None:
            raise ValueError(f"`extra_data` is not accepted for reason `{self.reason}`")
        parsed = model.model_validate(self.extra_data)
        # Stored the way it will be read: `mode="json"` keeps
        # `**flag.model_dump()` below handing the JSON column values it can
        # serialize, whatever a field is typed as. `exclude_none` keeps the
        # unanswered questions out of the row entirely, so that "not asked"
        # and "answered nothing" do not have to be told apart.
        self.extra_data = parsed.model_dump(mode="json", exclude_none=True) or None
        return self

    @model_validator(mode="after")
    def warn_about_an_unknown_reason(self) -> "FlagCreate":
        """Record, without refusing, a reason outside the taxonomy.

        The mobile app has been filing flags with the reason `"string"`, and
        it is not deployed from this repository. Refusing those outright
        would break reporting for everyone using it, so they are counted
        first and refused once the logs are quiet.
        """
        if self.reason is not None and self.reason not in VALID_REASONS:
            logger.warning(
                "Flag from %s (%s) carries the unknown reason %r",
                self.source,
                self.user_id,
                self.reason,
            )
        return self

    @model_validator(mode="after")
    def image_id_is_provided_when_type_is_image(self) -> "FlagCreate":
        """Validate that `image_id` is provided when flag type is `image`."""
        if self.type is IssueType.image and self.image_id is None:
            raise ValueError("`image_id` must be provided when flag type is `image`")
        return self

    @model_validator(mode="after")
    def barcode_should_not_be_provided_for_search_type(self) -> "FlagCreate":
        """Validate that `barcode` is not provided when flag type is
        `search`."""
        if self.type is IssueType.search and self.barcode is not None:
            raise ValueError(
                "`barcode` must not be provided when flag type is `search`"
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def generate_url(cls, data: Any) -> Any:
        """Generate a URL for the flag based on the flag type and flavor."""
        if not isinstance(data, dict):
            # Let Pydantic handle the validation
            return data
        flag_type = data.get("type")
        flavor = data.get("flavor")
        barcode = data.get("barcode")
        image_id = data.get("image_id")

        if not flag_type or flavor not in [f.value for f in Flavor]:
            # Let Pydantic handle the validation
            return data

        flavor_enum = Flavor[flavor]
        environment = settings.off_tld
        # Set-up a default URL in case validation fails

        if flag_type == "product":
            base_url = URLBuilder.world(flavor_enum, environment)
            data["url"] = f"{base_url}/product/{barcode}"
        elif flag_type == "image":
            if image_id:
                data["url"] = generate_image_url(
                    barcode, image_id, flavor_enum, environment
                )
            else:
                # Set-up a dummy URL in case image_id is not provided
                # Pydantic otherwise raises an error
                data["url"] = "http://localhost"

        return data


class Flag(FlagBase):
    id: int = Field(..., description="ID of the flag")
    ticket_id: int = Field(..., description="ID of the ticket associated with the flag")
    device_id: str = Field(..., description="Device ID of the flagger")
    product_revision: int | None = Field(
        None,
        description="Revision of the Open Food Facts product when the flag was "
        "created. It is captured from Open Food Facts on creation, and is null "
        "if the flag is not about a product, or if Open Food Facts could not be "
        "reached.",
    )
    created_at: datetime = Field(
        ...,
        description="Creation datetime of the flag, in UTC. It is stamped by "
        "the server when the flag is saved: a client cannot set it.",
    )


class FlagsByTicketIdRequest(BaseModel):
    ticket_ids: list[int]


def _flagged_image_id(item: FlagCreate | TicketCreate | TicketModel) -> str | None:
    """Return the id of the image a flag or a ticket is about, if any."""
    if item.type != IssueType.image or not item.barcode or not item.image_id:
        return None
    return item.image_id


def _capture_product_snapshot(flag: FlagCreate, with_image: bool) -> ProductSnapshot:
    """Read what the flag records about its product, in a single request.

    Recorded on creation because Open Food Facts only serves the current
    revision of a product: afterwards, neither the revision the flag was
    raised on nor the uploader of a since-deleted image can be recovered.

    `with_image` is false when the flag joins a ticket that already holds the
    image metadata, which then costs nothing to leave out of the request.

    Best effort: a search flag has no product to look up, and an Open Food
    Facts failure must not prevent the flag from being saved.
    """
    if not flag.barcode:
        return ProductSnapshot()
    image_id = _flagged_image_id(flag) if with_image else None
    return fetch_product_snapshot(flag.barcode, flag.flavor, image_id)


class ReasonDescription(BaseModel):
    """One reason, and what a report filed under it can carry."""

    value: ReasonType = Field(..., description="Value to send as a flag's `reason`")
    types: list[IssueType] = Field(
        ...,
        description="Types of issue the flag form offers this reason for. It "
        "is not enforced: the API accepts any reason for any type, because "
        "the clients disagree on the point.",
    )
    bot_only: bool = Field(
        ...,
        description="Whether the reason belongs to an automated source and is "
        "not offered to people.",
    )
    extra_data_schema: dict[str, Any] | None = Field(
        ...,
        description="JSON Schema of the `extra_data` this reason accepts, or "
        "null when it accepts none.",
    )


class GetReasonsResponse(BaseModel):
    reasons: list[ReasonDescription]


@api_v1_router.get("/reasons")
def get_reasons() -> GetReasonsResponse:
    """List the reasons a flag can be filed under.

    Served so that a client does not have to keep its own copy of the
    taxonomy in step with this one -- which is what went wrong before: the
    form, the filters and this API each had a list, and filtering by a reason
    the form actually submitted answered 422.

    Open to anyone logged in: it describes the form, and holds no report.
    """
    types_by_reason: dict[ReasonType, list[IssueType]] = {
        reason: [] for reason in ReasonType
    }
    for issue_type, reasons in REASONS_BY_TYPE.items():
        for reason in reasons:
            types_by_reason[reason].append(issue_type)

    reasons = []
    for reason in ReasonType:
        # Not every reason takes extra data, and the ones that do not are
        # still part of the list the form is built from.
        model = EXTRA_DATA_MODELS.get(reason)
        reasons.append(
            ReasonDescription(
                value=reason,
                types=types_by_reason[reason],
                bot_only=reason in BOT_ONLY_REASONS,
                extra_data_schema=(
                    model.model_json_schema() if model is not None else None
                ),
            )
        )

    return GetReasonsResponse(reasons=reasons)


@api_v1_router.post("/flags")
def create_flag(
    flag: FlagCreate,
    request: Request,
    _: Any = Depends(get_auth_dependency(UserStatus.isLoggedIn)),
) -> Flag:
    """Create a flag for a product.

    This function is used to create a flag for a product or an image.
    A flag is a request for a product or an image to be reviewed.
    A flag is associated with a ticket.
    A ticket is created if it does not exist for this product or image.
    A ticket can be associated with multiple flags.
    """
    with db:
        # Check if the flag already exists
        if (
            FlagModel.get_or_none(
                FlagModel.barcode == flag.barcode,
                FlagModel.url == flag.url,
                FlagModel.type == flag.type,
                FlagModel.flavor == flag.flavor,
                FlagModel.user_id == flag.user_id,
                FlagModel.reason == flag.reason,
            )
            is not None
        ):
            raise HTTPException(
                status_code=409,
                detail="Flag already exists",
            )

        # Search for existing ticket
        # With the same barcode, url, type and flavor
        ticket = TicketModel.get_or_none(
            TicketModel.barcode == flag.barcode,
            TicketModel.url == flag.url,
            TicketModel.type == flag.type,
            TicketModel.flavor == flag.flavor,
        )
        # Everything this flag captures from Open Food Facts comes from this
        # one product fetch: the revision it was raised on, and -- only when it
        # opens a ticket, which is what holds them -- the image upload details.
        snapshot = _capture_product_snapshot(flag, with_image=ticket is None)

        # If no ticket found, create a new one
        if ticket is None:
            ticket = _create_ticket(
                TicketCreate(
                    barcode=flag.barcode,
                    url=flag.url,
                    type=flag.type,
                    flavor=flag.flavor,
                    image_id=flag.image_id,
                ),
                snapshot,
            )
        elif ticket.status in CLOSED_TICKET_STATUSES:
            # Reopen the ticket if it was closed
            ticket.status = TicketStatus.open
            ticket.save()

        device_id = _get_device_id(request)
        return FlagModel.create(
            ticket=ticket,
            device_id=device_id,
            product_revision=snapshot.revision,
            created_at=datetime.utcnow(),
            **flag.model_dump(),
        )


def _own_flag_clause(user: AuthenticatedUser) -> list:
    """The `where` terms that keep a query to the flags `user` raised.

    Such flags are left to the moderators, who read every flag.
    """
    return [
        FlagModel.user_id == user.user_id,
        FlagModel.user_id != "",
        FlagModel.user_id.is_null(False),
    ]


def _readable_flags(user: AuthenticatedUser):
    """The flags `user` may read, as a query to narrow further.

    Every flag for a moderator, and only one's own for anyone else.
    """
    if user.is_moderator:
        return FlagModel.select()
    return FlagModel.select().where(*_own_flag_clause(user))


def _authorize_ticket_access(ticket_id: int, user: AuthenticatedUser) -> None:
    """Refuse a plain user a ticket that none of their own flags opened.

    A ticket gathers the flags of everyone who reported the same product or
    image, so reaching it through one's own flag must not hand over the
    others: it is only the ticket itself, and its moderation history, that a
    flagger gets to follow.
    """
    if user.is_moderator:
        return
    own_flag = (
        FlagModel.select()
        .where(FlagModel.ticket == ticket_id, *_own_flag_clause(user))
        .exists()
    )
    if not own_flag:
        # 404 rather than 403, as with a flag: which products other users
        # have reported is not something a flagger gets to probe for.
        raise HTTPException(status_code=404, detail="Not found")


def _flag_as_response(flag: FlagModel) -> dict:
    """Render a flag the way the API describes it.

    peewee names a foreign key after the Python attribute -- "ticket" -- while
    a flag is published with the "ticket_id" of its ticket, so the raw rows
    cannot be handed to the response model as they come.
    """
    data = model_to_dict(flag, recurse=False)
    data["ticket_id"] = data.pop("ticket")
    return data


class GetFlagsResponse(BaseModel):
    flags: list[Flag]


@api_v1_router.get("/flags")
def get_flags(
    user: AuthenticatedUser = Depends(authenticated_user),
) -> GetFlagsResponse:
    """Get all flags.

    A moderator gets every flag. Any other logged-in user gets the flags they
    raised themselves, and only those.
    """
    with db:
        query = _readable_flags(user)
        return GetFlagsResponse(flags=[_flag_as_response(flag) for flag in query])


@api_v1_router.get("/flags/{flag_id}")
def get_flag(
    flag_id: int, user: AuthenticatedUser = Depends(authenticated_user)
) -> Flag:
    """Get a flag by ID.

    A flag is readable by its author and by the moderators. For anyone else
    it answers 404, the same as a flag that does not exist: that someone
    reported a given product is itself part of what the flag discloses.
    """
    with db:
        flag = _readable_flags(user).where(FlagModel.id == flag_id).first()
        if flag is None:
            raise HTTPException(status_code=404, detail="Not found")
        return flag


def _create_ticket(ticket: TicketCreate, snapshot: ProductSnapshot):
    """Create a ticket, with what the flag's product fetch captured of it."""
    return TicketModel.create(
        **ticket.model_dump(),
        image_uploader=snapshot.image_uploader,
        image_uploaded_at=snapshot.image_uploaded_at,
    )


def _with_comment_counts(tickets: list[dict]) -> list[dict]:
    """Add its `comment_count` to each ticket, in one query for all of them."""
    ticket_ids = [ticket["id"] for ticket in tickets]
    counts = {}
    if ticket_ids:
        counts = dict(
            TicketCommentModel.select(
                TicketCommentModel.ticket, fn.COUNT(TicketCommentModel.id)
            )
            .where(TicketCommentModel.ticket.in_(ticket_ids))
            .group_by(TicketCommentModel.ticket)
            .tuples()
        )
    return [
        {**ticket, "comment_count": counts.get(ticket["id"], 0)} for ticket in tickets
    ]


def _with_labels(tickets: list[dict]) -> list[dict]:
    """Add its `labels` to each ticket, in one query for all of them."""
    ticket_ids = [ticket["id"] for ticket in tickets]
    labels = defaultdict(list)
    if ticket_ids:
        query = (
            TicketLabelModel.select(TicketLabelModel, LabelModel)
            .join(LabelModel)
            .where(TicketLabelModel.ticket.in_(ticket_ids))
            .order_by(LabelModel.name_key)
        )
        for ticket_label in query:
            labels[ticket_label.ticket_id].append(
                _label_as_response(ticket_label.label)
            )
    return [{**ticket, "labels": labels.get(ticket["id"], [])} for ticket in tickets]


def _tickets_as_response(tickets: list[dict], with_labels: bool) -> list[dict]:
    """Add what a ticket response holds beyond the ticket row itself.

    `with_labels` is for moderators only: labels are internal to moderation.
    """
    tickets = _with_comment_counts(tickets)
    return _with_labels(tickets) if with_labels else tickets


def _ticket_as_response(ticket: TicketModel, with_labels: bool = True) -> dict:
    return _tickets_as_response([model_to_dict(ticket)], with_labels)[0]


class GetTicketsResponse(BaseModel):
    """Response model for get_tickets endpoint."""

    tickets: list[Ticket]
    max_page: int
    total: int


# Whitelist of ticket fields that GET /tickets can sort by. Never pass raw
# query input to getattr()/order_by() directly.
TICKET_SORTABLE_FIELDS = {
    "id": TicketModel.id,
    "barcode": TicketModel.barcode,
    "status": TicketModel.status,
    "type": TicketModel.type,
    "flavor": TicketModel.flavor,
    "created_at": TicketModel.created_at,
}


@api_v1_router.get("/tickets")
def get_tickets(
    barcode: str | None = None,
    status: TicketStatus | None = None,
    type_: IssueType | None = None,
    flavor: Flavor | None = None,
    reason: Annotated[list[ReasonType] | None, Query()] = None,
    label: Annotated[list[int] | None, Query()] = None,
    sort_by: str = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1)] = 10,
    user: AuthenticatedUser = Depends(authenticated_user),
) -> GetTicketsResponse:
    """Get all tickets.

    A moderator lists every ticket. Any other logged-in user lists only the
    tickets one of their own flags is attached to.

    `label` keeps the tickets that have any of the given labels. It is a
    moderator filter, ignored for anyone else.
    """
    if sort_by not in TICKET_SORTABLE_FIELDS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid sort_by field, must be one of {list(TICKET_SORTABLE_FIELDS)}",
        )
    with db:
        offset = (page - 1) * page_size
        # Get IDs of flags with the specified filters
        where_clause = []
        if barcode:
            where_clause.append(TicketModel.barcode == barcode)
        if status:
            where_clause.append(TicketModel.status == status)
        if type_:
            where_clause.append(TicketModel.type == type_)
        if flavor:
            where_clause.append(TicketModel.flavor == flavor)
        # Both the tickets a plain user may see and the `reason` filter
        # select tickets through their flags, so they go through the same
        # subquery -- which also keeps a plain user from matching a ticket on
        # the reason someone else gave.
        flag_clause = [] if user.is_moderator else _own_flag_clause(user)
        if reason:
            flag_clause.append(FlagModel.reason.in_(reason))
        if flag_clause:
            subquery = FlagModel.select(FlagModel.ticket_id).where(*flag_clause)
            where_clause.append(TicketModel.id.in_(subquery))
        if label and user.is_moderator:
            labelled = TicketLabelModel.select(TicketLabelModel.ticket_id).where(
                TicketLabelModel.label.in_(label)
            )
            where_clause.append(TicketModel.id.in_(labelled))

        # peewee's .where() raises on zero arguments (reduce() of an empty
        # iterable), so only apply it when there is at least one filter --
        # this is the plain, unfiltered "list everything" query otherwise.
        query = TicketModel.select()
        if where_clause:
            query = query.where(*where_clause)

        # Get the total number of tickets with the specified filters
        count = query.count()
        max_page = count // page_size + int(count % page_size != 0)
        if page > max_page:
            return GetTicketsResponse(tickets=[], max_page=max_page, total=count)

        sort_field = TICKET_SORTABLE_FIELDS[sort_by]
        order_expr = sort_field.asc() if sort_order == "asc" else sort_field.desc()
        return GetTicketsResponse(
            tickets=_tickets_as_response(
                list(
                    query.order_by(order_expr).offset(offset).limit(page_size).dicts()
                ),
                with_labels=user.is_moderator,
            ),
            max_page=max_page,
            total=count,
        )


@api_v1_router.get("/tickets/{ticket_id}")
def get_ticket(
    ticket_id: int, user: AuthenticatedUser = Depends(authenticated_user)
) -> Ticket:
    """Get a ticket by ID.

    Readable by the moderators, and by the users who flagged it.
    """
    with db:
        _authorize_ticket_access(ticket_id, user)
        try:
            return _ticket_as_response(
                TicketModel.get_by_id(ticket_id), with_labels=user.is_moderator
            )
        except DoesNotExist:
            raise HTTPException(status_code=404, detail="Not found")


@api_v1_router.post("/flags/batch")
def get_flags_by_ticket_batch(
    flag_request: FlagsByTicketIdRequest,
    user: AuthenticatedUser = Depends(authenticated_user),
):
    """Get all flags for tickets by IDs.

    A moderator gets every flag on those tickets. Any other logged-in user
    gets only their own, so a ticket they flagged comes back holding their
    flag alone. A ticket they did not flag is simply absent from the answer.
    """
    with db:
        query = _readable_flags(user).where(
            FlagModel.ticket_id.in_(flag_request.ticket_ids)
        )
        flags = list(query.dicts())

    ticket_id_to_flags = defaultdict(list)
    for flag in flags:
        ticket_id_to_flags[flag["ticket"]].append(flag)

    return {"ticket_id_to_flags": dict(ticket_id_to_flags)}


def _capture_image_upload_metadata_if_needed(ticket: TicketModel) -> None:
    """Fill in the image upload metadata of a ticket that has none yet.

    Capturing it is best effort, so a ticket created while Open Food Facts was
    unreachable has nothing: try again on every closing action, as long as the
    image has not been deleted in the meantime.
    """
    image_id = _flagged_image_id(ticket)
    if ticket.image_uploader is not None:
        # The data is already present
        return
    if image_id is None:
        # It's not about an  image
        return
    ticket.image_uploader, ticket.image_uploaded_at = fetch_image_upload_metadata(
        ticket.barcode, image_id, ticket.flavor
    )


def _update_ticket_status(
    ticket_id: int,
    new_status: TicketStatus,
    user_id: str,
    at: datetime | None = None,
) -> TicketModel:
    """Update a ticket's status and record who did it, if it changed.

    `at` is when the action is recorded, now by default.
    """
    try:
        ticket = TicketModel.get_by_id(ticket_id)
    except DoesNotExist:
        raise HTTPException(status_code=404, detail="Not found")
    if ticket.status != new_status:
        ticket.status = new_status

        _capture_image_upload_metadata_if_needed(ticket)

        ticket.save()
        ModeratorActionModel.create(
            ticket=ticket,
            user_id=user_id,
            action_type=new_status,
            created_at=at or datetime.utcnow(),
        )
    return ticket


@api_v1_router.put("/tickets/{ticket_id}/status")
def update_ticket_status(
    ticket_id: int,
    status: TicketStatus,
    user_id: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> Ticket:
    """Update the status of a ticket by ID.

    This function is used to update the status of a ticket by its ID.
    """
    with db:
        ticket = _update_ticket_status(ticket_id, status, user_id)
        return _ticket_as_response(ticket)


#: The `product_type` Open Food Facts stores for each project a product can
#: be moved to. Saving a product with another type moves it to that project's
#: server. The pro platform is absent: it is Open Food Facts seen by
#: producers, not a project of its own.
PRODUCT_TYPE_BY_FLAVOR = {
    Flavor.off: "food",
    Flavor.obf: "beauty",
    Flavor.opff: "petfood",
    Flavor.opf: "product",
}


class MoveProductRequest(BaseModel):
    flavor: Literal[Flavor.off, Flavor.obf, Flavor.opff, Flavor.opf] = Field(
        ..., description="Flavor (project) to move the product to"
    )
    comment: str | None = Field(
        None,
        description="Reason for the move, recorded in the product history. "
        "It is also saved as a comment on the ticket, just before it is closed.",
    )


@api_v1_router.post("/tickets/{ticket_id}/move_product")
def move_ticket_product(
    ticket_id: int,
    body: MoveProductRequest,
    session: ModeratorSession = Depends(moderator_session),
) -> Ticket:
    """Move the product of a ticket to another project, and close the ticket
    as fixed.

    This is how a `not_a_product` report is resolved: a cosmetic reported on
    Open Food Facts goes to Open Beauty Facts. The product is moved first, and
    the ticket is only closed once Open Food Facts has accepted the move, so a
    failure leaves it open.

    The ticket keeps the flavor it was reported on, which is where the flags
    were raised.
    """
    with db:
        try:
            ticket = TicketModel.get_by_id(ticket_id)
        except DoesNotExist:
            raise HTTPException(status_code=404, detail="Not found")
        if ticket.barcode is None:
            raise HTTPException(
                status_code=400, detail="This ticket is not about a product"
            )
        if ticket.flavor == Flavor.off_pro.value:
            raise HTTPException(
                status_code=400,
                detail="A product of the pro platform is moved from Open Food Facts",
            )
        if ticket.flavor == body.flavor.value:
            raise HTTPException(
                status_code=400, detail="The product is already on this project"
            )

        update_product(
            ticket.barcode,
            {"product_type": PRODUCT_TYPE_BY_FLAVOR[body.flavor]},
            ticket.flavor,
            session.session_cookie,
            comment=body.comment,
        )
        logger.info(
            "%s moved %s from %s to %s",
            session.user_id,
            ticket.barcode,
            ticket.flavor,
            body.flavor.value,
        )
        with db.atomic():
            if body.comment and body.comment.strip():
                ticket = _close_with_comment(
                    ticket,
                    TicketStatus.closed_fixed,
                    body.comment.strip()[:COMMENT_MAX_LENGTH],
                    session.user_id,
                )
            else:
                ticket = _update_ticket_status(
                    ticket_id, TicketStatus.closed_fixed, session.user_id
                )
        return _ticket_as_response(ticket)


COMMENT_MAX_LENGTH = 2000

CommentText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=COMMENT_MAX_LENGTH
    ),
]


class TicketComment(BaseModel):
    id: int = Field(..., description="ID of the comment")
    ticket_id: int = Field(..., description="ID of the ticket it was written on")
    moderator_action_id: int = Field(
        ..., description="ID of the `comment` moderator action it was recorded with"
    )
    user_id: str = Field(
        ..., description="Open Food Facts User ID of the moderator who wrote it"
    )
    text: str = Field(..., description="The comment")
    created_at: datetime = Field(..., description="When it was written")


def _comment_as_response(comment: TicketCommentModel) -> TicketComment:
    # Built by hand: peewee names the foreign keys after the Python
    # attributes ("ticket"), not after the columns the API publishes.
    return TicketComment(
        id=comment.id,
        ticket_id=comment.ticket_id,
        moderator_action_id=comment.moderator_action_id,
        user_id=comment.user_id,
        text=comment.text,
        created_at=comment.created_at,
    )


class CommentCreate(BaseModel):
    text: CommentText = Field(
        ...,
        description="The comment. It is visible to the moderators, and to the "
        "users who flagged the ticket.",
    )


class CloseWithCommentRequest(BaseModel):
    status: Literal[TicketStatus.closed_no_issue, TicketStatus.closed_fixed] = Field(
        ..., description="How the ticket is closed"
    )
    comment: CommentText = Field(
        ..., description="Why, visible to the users who flagged the ticket too"
    )


class GetCommentsResponse(BaseModel):
    comments: list[TicketComment]
    total: int


def _get_ticket_or_404(ticket_id: int) -> TicketModel:
    try:
        return TicketModel.get_by_id(ticket_id)
    except DoesNotExist:
        raise HTTPException(status_code=404, detail="Not found")


def _add_comment(
    ticket: TicketModel, text: str, user_id: str, at: datetime | None = None
) -> TicketCommentModel:
    """Save a comment along with the `comment` action that records it."""
    at = at or datetime.utcnow()
    action = ModeratorActionModel.create(
        ticket=ticket, user_id=user_id, action_type=ActionType.comment, created_at=at
    )
    return TicketCommentModel.create(
        ticket=ticket,
        moderator_action=action,
        user_id=user_id,
        text=text,
        created_at=at,
    )


def _close_with_comment(
    ticket: TicketModel, status: TicketStatus, text: str, user_id: str
) -> TicketModel:
    """Comment on a ticket, then close it.

    The comment and the status change stay two actions. The close is stamped
    one millisecond after the comment, so that the history, sorted by date,
    always reads the comment first even though both are written at once.
    Call it inside a transaction.
    """
    comment = _add_comment(ticket, text, user_id)
    return _update_ticket_status(
        ticket.id,
        status,
        user_id,
        at=comment.created_at + timedelta(milliseconds=1),
    )


@api_v1_router.get("/tickets/{ticket_id}/comments")
def get_ticket_comments(
    ticket_id: int,
    page: int = 1,
    page_size: int = 100,
    user: AuthenticatedUser = Depends(authenticated_user),
) -> GetCommentsResponse:
    """Get the comments of a ticket, oldest first.

    Readable by the moderators, and by the users who flagged the ticket.
    """
    with db:
        _authorize_ticket_access(ticket_id, user)
        _get_ticket_or_404(ticket_id)
        query = TicketCommentModel.select().where(
            TicketCommentModel.ticket == ticket_id
        )
        total = query.count()
        comments = (
            query.order_by(TicketCommentModel.created_at, TicketCommentModel.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return GetCommentsResponse(
            comments=[_comment_as_response(comment) for comment in comments],
            total=total,
        )


@api_v1_router.post("/tickets/{ticket_id}/comments")
def add_ticket_comment(
    ticket_id: int,
    body: CommentCreate,
    user_id: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> TicketComment:
    """Comment on a ticket.

    The comment is recorded as a `comment` moderator action. It is visible to
    the moderators, and to the users who flagged the ticket.
    """
    with db:
        ticket = _get_ticket_or_404(ticket_id)
        with db.atomic():
            comment = _add_comment(ticket, body.text, user_id)
        return _comment_as_response(comment)


@api_v1_router.post("/tickets/{ticket_id}/close_with_comment")
def close_ticket_with_comment(
    ticket_id: int,
    body: CloseWithCommentRequest,
    user_id: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> Ticket:
    """Comment on a ticket and close it.

    Two moderator actions are recorded: the comment, then the status change
    one millisecond later. If the ticket already has that status, only the
    comment is recorded.
    """
    with db:
        ticket = _get_ticket_or_404(ticket_id)
        with db.atomic():
            ticket = _close_with_comment(ticket, body.status, body.comment, user_id)
        return _ticket_as_response(ticket)


LabelName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]


def _label_key(name: str) -> str:
    """What makes two label names the same label: case does not count."""
    return name.casefold()


class LabelWithCount(Label):
    ticket_count: int = Field(..., description="Number of tickets with the label")


class GetLabelsResponse(BaseModel):
    labels: list[LabelWithCount]


class LabelCreate(BaseModel):
    name: LabelName = Field(..., description="Name of the label")
    color: LabelColor | None = Field(None, description="Color of the label")


class LabelUpdate(BaseModel):
    name: LabelName | None = Field(None, description="New name of the label")
    color: LabelColor | None = Field(None, description="New color of the label")


def _get_label_or_404(label_id: int) -> LabelModel:
    try:
        return LabelModel.get_by_id(label_id)
    except DoesNotExist:
        raise HTTPException(status_code=404, detail="Label not found")


@api_v1_router.get("/labels")
def get_labels(
    _: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> GetLabelsResponse:
    """Get every label, by name, with the number of tickets that have it."""
    with db:
        query = (
            LabelModel.select(
                LabelModel,
                fn.COUNT(TicketLabelModel.id).alias("ticket_count"),
            )
            .join(TicketLabelModel, join_type=JOIN.LEFT_OUTER)
            .group_by(LabelModel.id)
            .order_by(LabelModel.name_key)
        )
        return GetLabelsResponse(
            labels=[
                LabelWithCount(
                    **_label_as_response(label).model_dump(),
                    ticket_count=label.ticket_count,
                )
                for label in query
            ]
        )


@api_v1_router.post("/labels")
def create_label(
    body: LabelCreate,
    user_id: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> Label:
    """Create a label.

    If a label already has that name, whatever its case, it is returned
    instead: two moderators creating "vandal" at once get the same label.
    """
    with db:
        existing = LabelModel.get_or_none(LabelModel.name_key == _label_key(body.name))
        if existing is not None:
            return _label_as_response(existing)
        label = LabelModel.create(
            name=body.name,
            name_key=_label_key(body.name),
            color=body.color,
            created_by=user_id,
            created_at=datetime.utcnow(),
        )
        return _label_as_response(label)


@api_v1_router.patch("/labels/{label_id}")
def update_label(
    label_id: int,
    body: LabelUpdate,
    _: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> Label:
    """Rename or recolor a label. Labels cannot be deleted."""
    with db:
        label = _get_label_or_404(label_id)
        if body.name is not None:
            key = _label_key(body.name)
            taken = LabelModel.get_or_none(
                (LabelModel.name_key == key) & (LabelModel.id != label_id)
            )
            if taken is not None:
                raise HTTPException(
                    status_code=409, detail="Another label already has this name"
                )
            label.name, label.name_key = body.name, key
        if body.color is not None:
            label.color = body.color
        label.save()
        return _label_as_response(label)


def _record_label_action(
    ticket: TicketModel, label: LabelModel, action_type: ActionType, user_id: str
) -> None:
    ModeratorActionModel.create(
        ticket=ticket,
        user_id=user_id,
        action_type=action_type,
        label=label,
        created_at=datetime.utcnow(),
    )


@api_v1_router.post("/tickets/{ticket_id}/labels/{label_id}")
def add_ticket_label(
    ticket_id: int,
    label_id: int,
    user_id: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> Ticket:
    """Put a label on a ticket, recorded as a `label_added` action.

    Nothing happens, and no action is recorded, if the ticket already has it.
    """
    with db:
        ticket = _get_ticket_or_404(ticket_id)
        label = _get_label_or_404(label_id)
        with db.atomic():
            already = TicketLabelModel.get_or_none(ticket=ticket_id, label=label_id)
            if already is None:
                TicketLabelModel.create(
                    ticket=ticket,
                    label=label,
                    user_id=user_id,
                    created_at=datetime.utcnow(),
                )
                _record_label_action(ticket, label, ActionType.label_added, user_id)
        return _ticket_as_response(ticket)


@api_v1_router.delete("/tickets/{ticket_id}/labels/{label_id}")
def remove_ticket_label(
    ticket_id: int,
    label_id: int,
    user_id: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> Ticket:
    """Take a label off a ticket, recorded as a `label_removed` action.

    Nothing happens, and no action is recorded, if the ticket does not have it.
    """
    with db:
        ticket = _get_ticket_or_404(ticket_id)
        label = _get_label_or_404(label_id)
        with db.atomic():
            removed = (
                TicketLabelModel.delete()
                .where(
                    (TicketLabelModel.ticket == ticket_id)
                    & (TicketLabelModel.label == label_id)
                )
                .execute()
            )
            if removed:
                _record_label_action(ticket, label, ActionType.label_removed, user_id)
        return _ticket_as_response(ticket)


class ModeratorAction(BaseModel):
    id: int = Field(..., description="ID of the moderator action")
    action_type: ActionType = Field(
        ...,
        description="What the action did: the ticket status it set, or `comment`",
    )
    user_id: str = Field(..., description="Open Food Facts User ID of the moderator")
    ticket_id: int = Field(..., description="ID of the ticket this action was taken on")
    created_at: datetime = Field(..., description="When the action was taken")
    comment: TicketComment | None = Field(
        None, description="The comment, on a `comment` action"
    )
    label: Label | None = Field(
        None,
        description="The label added or removed, on `label_added` and "
        "`label_removed` actions",
    )


class GetModeratorActionsResponse(BaseModel):
    """Response model for ticket- and user-scoped moderator action listings."""

    actions: list[ModeratorAction]
    total: int


def _list_moderator_actions(
    where_clause: list, page: int, page_size: int
) -> GetModeratorActionsResponse:
    offset = (page - 1) * page_size
    total = ModeratorActionModel.select().where(*where_clause).count()
    # Built from model instances rather than .dicts(): peewee's .dicts()
    # emits the FK column under the Python attribute name ("ticket"),
    # not the "ticket_id" the response model expects.
    actions = list(
        ModeratorActionModel.select()
        .where(*where_clause)
        .order_by(
            ModeratorActionModel.created_at.desc(), ModeratorActionModel.id.desc()
        )
        .offset(offset)
        .limit(page_size)
    )
    # The comments of the page, in one query rather than one per action.
    comments = {}
    if actions:
        comments = {
            comment.moderator_action_id: _comment_as_response(comment)
            for comment in TicketCommentModel.select().where(
                TicketCommentModel.moderator_action.in_([a.id for a in actions])
            )
        }
    # Their labels, in one query too.
    label_ids = {a.label_id for a in actions if a.label_id is not None}
    labels = {}
    if label_ids:
        labels = {
            label.id: _label_as_response(label)
            for label in LabelModel.select().where(LabelModel.id.in_(label_ids))
        }
    return GetModeratorActionsResponse(
        actions=[
            ModeratorAction(
                id=action.id,
                action_type=action.action_type,
                user_id=action.user_id,
                ticket_id=action.ticket_id,
                created_at=action.created_at,
                comment=comments.get(action.id),
                label=labels.get(action.label_id),
            )
            for action in actions
        ],
        total=total,
    )


@api_v1_router.get("/tickets/{ticket_id}/actions")
def get_ticket_actions(
    ticket_id: int,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1)] = 10,
    user: AuthenticatedUser = Depends(authenticated_user),
) -> GetModeratorActionsResponse:
    """Get the moderation history of a ticket, most recent first.

    Readable by the moderators, and by the users who flagged the ticket: what
    was done about a report is answered to whoever made it. Label changes are
    left out for the latter, as labels are internal to moderation.
    """
    with db:
        _authorize_ticket_access(ticket_id, user)
        where_clause = [ModeratorActionModel.ticket == ticket_id]
        if not user.is_moderator:
            where_clause.append(
                ModeratorActionModel.action_type.not_in(MODERATOR_ONLY_ACTION_TYPES)
            )
        return _list_moderator_actions(where_clause, page, page_size)


@api_v1_router.get("/moderator_actions/me")
def get_my_actions(
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1)] = 10,
    user_id: str = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> GetModeratorActionsResponse:
    """Get the moderation history of the current user, most recent first."""
    with db:
        return _list_moderator_actions(
            [ModeratorActionModel.user_id == user_id], page, page_size
        )


class StatsResponse(BaseModel):
    """Response model for get_stats endpoint."""

    total_tickets: int = Field(
        ..., description="Total number of tickets in the database"
    )
    tickets_by_status: dict = Field(
        ...,
        description="A dictionary with ticket status as keys and the count of tickets as values",
    )
    tickets_by_flavor: dict = Field(
        ...,
        description="A dictionary with ticket flavor as keys and the count of tickets as values",
    )
    tickets_by_type: dict = Field(
        ...,
        description="A dictionary with ticket type as keys and the count of tickets as values",
    )
    n_days: int = Field(
        ...,
        description="The number of days for which the data is fetched",
    )
    start_date: str = Field(
        ..., description="The start date of the data range in ISO format"
    )
    end_date: str = Field(
        ..., description="The end date of the data range in ISO format"
    )


@api_v1_router.get("/stats")
def get_stats(
    n_days: int = 31,
    _: Any = Depends(get_auth_dependency(UserStatus.isModerator)),
) -> StatsResponse:
    """Get number of tickets by status for the last n days.

    Args:
        n_days (int): The number of days from which to fetch ticket data.
        Default is 31 days.
    """
    with db:
        # Return the total number of tickets
        total_tickets = TicketModel.select().count()

        # Get the total number of tickets created in the last n days
        start_date = datetime.now(timezone.utc) - timedelta(days=n_days)
        # Query for getting the count of tickets by status in the last n days
        tickets = (
            TicketModel.select(
                TicketModel.status, fn.COUNT(TicketModel.id).alias("count")
            )
            .where(TicketModel.created_at >= start_date)
            .group_by(TicketModel.status)
        )
        # Idem group by flavor
        tickets_by_flavor = (
            TicketModel.select(
                TicketModel.flavor, fn.COUNT(TicketModel.id).alias("count")
            )
            .where(TicketModel.created_at >= start_date)
            .group_by(TicketModel.flavor)
        )
        # Idem group by type
        tickets_by_type = (
            TicketModel.select(
                TicketModel.type, fn.COUNT(TicketModel.id).alias("count")
            )
            .where(TicketModel.created_at >= start_date)
            .group_by(TicketModel.type)
        )

    # Prepare the results
    result = StatsResponse(
        total_tickets=total_tickets,
        tickets_by_status={ticket.status: ticket.count for ticket in tickets},
        tickets_by_flavor={ticket.flavor: ticket.count for ticket in tickets_by_flavor},
        tickets_by_type={ticket.type: ticket.count for ticket in tickets_by_type},
        n_days=n_days,
        start_date=start_date.isoformat(),
        end_date=datetime.now(timezone.utc).isoformat(),
    )
    return result


class StatusResponse(BaseModel):
    status: str = Field(..., description="Health status of the API")


@api_v1_router.get("/status")
def status() -> StatusResponse:
    """Health check endpoint."""
    return StatusResponse(status="ok")


# Route only available in dev mode
# This route is used to set the session cookie for the auth server
class SessionBody(BaseModel):
    session: str


auth_server_static = os.getenv("AUTH_SERVER_STATIC")
if auth_server_static and auth_server_static != "":

    @api_v1_router.post("/set_session_cookie")
    def set_session_cookie(request: Request, body: SessionBody):
        """Set the session cookie for the auth server.
        This route is only available in dev mode.
        To use it, set the AUTH_SERVER_STATIC
        environment variable to the auth server URL.
        Connect to the auth server and copy the session cookie.
        Then, call this endpoint with the session cookie in the body.
        """
        response = PlainTextResponse("Session cookie set")
        response.set_cookie(key="session", value=body.session)
        return response


# Acting on Open Food Facts lives in its own module; its routes are part of
# the same /api/v1 surface, and its failures are reported like any other.
api_v1_router.include_router(moderation_router)
app.add_exception_handler(OFFAPIError, off_api_error_handler)

app.include_router(api_v1_router)
