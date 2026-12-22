from pydantic import BaseModel, Field, field_validator
from typing import List, Optional, Dict, Literal
from datetime import datetime
import shortuuid

class Event(BaseModel):
    """
    Represents a single rally/point or timeout event in a match.
    Matches the schema expected by the core rendering engine.
    """
    start: float = Field(..., description="Start time of the rally/point in seconds from video start")
    end: float = Field(..., description="End time of the rally/point in seconds from video start")
    winner: Optional[str] = Field(None, description="Name of the winning player for this point, or None if no score change")
    timeout_player: Optional[str] = Field(None, description="Name of the player who called a timeout after this point, or None")
    isHighlight: bool = Field(False, description="Whether this clip should be included in the highlights compilation")
    game: Optional[int] = Field(None, description="Dynamically computed game number (1-indexed)")


class RenderOptions(BaseModel):
    highlights_only: bool = Field(False, description="Whether to include only tagged highlight rallies")
    include_scoreboard: bool = Field(True, description="Whether to overlay the dynamic live scoreboards")
    scoreboard_artwork: str = Field("classic", description="Scoreboard artwork design ('classic' or 'simple')")
    scoreboard_position: str = Field("bottom-left", description="Scoreboard quadrant position ('bottom-left', 'bottom-right', 'top-left', 'top-right')")
    scoreboard_theme: str = Field("dark-blue", description="Visual theme ('dark-blue', 'classic-black', 'vibrant-red', 'emerald-green', 'cyber-purple')")
    scoreboard_scale: float = Field(1.0, description="Scale multiplier (0.8 to 1.2)")
    scoreboard_sets_color: str = Field("gold", description="Color for set score ('gold', 'silver', 'cyan', 'green', 'red')")
    scoreboard_sets_bg: str = Field("transparent", description="Set column background style ('transparent', 'solid-dark', 'gold-badge', 'accent-blue', 'subtle-glass')")
    scoreboard_border_style: str = Field("rounded", description="Card corner style ('rounded' or 'sharp')")
    scoreboard_font_style: str = Field("modern", description="Typography style ('modern', 'condensed', 'serif', 'monospace')")
    include_game_cards: bool = Field(True, description="Whether to insert inter-game 'Game X' title cards")
    cpu_mode: bool = Field(True, description="Whether to use CPU software encoding (libx264) vs GPU hardware")


class YouTubeUploadInfo(BaseModel):
    status: str = Field("idle", description="Upload status: 'uploading', 'completed', 'failed', or 'cancelled'")
    progress: int = Field(0, description="Upload completion percentage (0 to 100)")
    stage: str = Field("Initializing", description="Human-readable upload stage")
    title: Optional[str] = Field(None, description="YouTube video title")
    privacy_status: Optional[str] = Field("unlisted", description="Requested privacy status: 'private', 'unlisted', or 'public'")
    video_id: Optional[str] = Field(None, description="Uploaded YouTube video ID")
    video_url: Optional[str] = Field(None, description="Public/unlisted watch URL on YouTube")
    studio_url: Optional[str] = Field(None, description="YouTube Studio edit URL for managing visibility/settings")
    error: Optional[str] = Field(None, description="Error message if upload failed")
    started_at: Optional[str] = Field(None, description="ISO timestamp when upload started")
    completed_at: Optional[str] = Field(None, description="ISO timestamp when upload completed")


class YouTubeUploadRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=100, description="YouTube video title (1-100 chars)")
    description: str = Field("", max_length=5000, description="YouTube video description (max 5000 chars)")
    privacy_status: Literal["private", "unlisted", "public"] = Field("unlisted", description="Desired YouTube visibility")
    tags: Optional[List[str]] = Field(None, description="Optional YouTube video tags")
    auth_code: Optional[str] = Field(None, description="One-time Google OAuth authorization code (GIS Code Model)")
    access_token: Optional[str] = Field(None, description="Short-lived Google OAuth access token (GIS Token Model)")

    @field_validator("title")
    @classmethod
    def validate_title_non_blank(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("Video title cannot be empty or whitespace only.")
        return stripped


class RenderJob(BaseModel):
    id: str = Field(default_factory=lambda: shortuuid.uuid(), description="Unique identifier for this render job")
    type: str = Field("full_match", description="Type of render ('full_match' or 'highlights')")
    label: str = Field("Full Scored Match", description="Human-readable title for this render")
    filename: Optional[str] = Field(None, description="Filename of the rendered output video")
    options: RenderOptions = Field(default_factory=RenderOptions, description="Render configuration options")
    status: str = Field("rendering", description="Current status: 'queued', 'pending', 'rendering', 'completed', or 'failed'")
    progress: int = Field(0, description="Completion percentage (0 to 100)")
    stage: str = Field("Initializing", description="Human-readable stage description")
    error: Optional[str] = Field(None, description="Error message if rendering failed")
    created_at: str = Field(default_factory=lambda: datetime.utcnow().isoformat() + "Z", description="ISO timestamp of render start")
    completed_at: Optional[str] = Field(None, description="ISO timestamp of render completion")
    render_duration_seconds: Optional[float] = Field(None, description="Total render execution duration in seconds")
    video_duration_seconds: Optional[float] = Field(None, description="Actual duration of the output video in seconds")
    video_url: Optional[str] = Field(None, description="Playback/download URL for the rendered video")
    youtube_upload: Optional[YouTubeUploadInfo] = Field(None, description="Latest YouTube upload status and metadata")


class RenderCreate(BaseModel):
    type: Optional[str] = Field("full_match", description="Type of render ('full_match' or 'highlights')")
    label: Optional[str] = Field(None, description="Optional custom title for this render")
    options: Optional[RenderOptions] = Field(default_factory=RenderOptions, description="Render configuration options")


class MatchBase(BaseModel):
    name: str = Field(..., description="Descriptive name of the match (e.g. 'Jonsen vs. Ryan Lin')")
    player1: str = Field(..., description="Name of Player 1")
    player2: str = Field(..., description="Name of Player 2")
    first_server: Optional[str] = Field("player1", description="Player who served first in Game 1 ('player1' or 'player2')")


class MatchCreate(MatchBase):
    pass


class MatchUpdate(BaseModel):
    name: Optional[str] = None
    player1: Optional[str] = None
    player2: Optional[str] = None
    first_server: Optional[str] = None
    events: Optional[List[Event]] = None
    renders: Optional[List[RenderJob]] = None
    video_filename: Optional[str] = None
    original_filename: Optional[str] = None
    rendered_video_filename: Optional[str] = None
    fps: Optional[float] = None
    duration: Optional[float] = None
    width: Optional[int] = None
    height: Optional[int] = None
    preview_video_filename: Optional[str] = None
    preview_video_480p_filename: Optional[str] = None
    post_processing_status: Optional[str] = Field(
        None,
        description="Background post-processing status: 'queued', 'processing', 'completed', or 'failed'"
    )
    post_processing_stage: Optional[str] = Field(
        None,
        description="Human-readable description of the current post-processing stage"
    )


class Match(MatchBase):
    """
    Represents a full Match record stored in the database.
    """
    id: str = Field(default_factory=lambda: shortuuid.uuid(), description="Unique ShortUUID identifier for the match")
    owner_username: Optional[str] = Field("admin", description="The email address of the account that uploaded this match")
    owner_id: Optional[str] = Field(None, description="The permanent Google sub ID of the owner")
    created_at: str = Field(default_factory=lambda: datetime.utcnow().isoformat() + "Z", description="ISO timestamp of match creation")
    video_filename: Optional[str] = Field(None, description="Filename of the uploaded raw video")
    original_filename: Optional[str] = Field(None, description="Original human-readable filename uploaded by the user")
    rendered_video_filename: Optional[str] = Field(None, description="Filename of the compiled highlights video output")
    preview_video_filename: Optional[str] = Field(None, description="Filename of the 720p scaled-down preview video")
    preview_video_480p_filename: Optional[str] = Field(None, description="Filename of the 480p low-bandwidth preview video")
    post_processing_status: Optional[str] = Field(
        None,
        description="Background post-processing status: 'queued', 'processing', 'completed', or 'failed'"
    )
    post_processing_stage: Optional[str] = Field(
        None,
        description="Human-readable description of the current post-processing stage"
    )
    fps: Optional[float] = Field(None, description="Frames per second of the source video")
    duration: Optional[float] = Field(None, description="Duration in seconds of the source video")
    width: Optional[int] = Field(None, description="Width in pixels of the source video")
    height: Optional[int] = Field(None, description="Height in pixels of the source video")
    events: List[Event] = Field(default_factory=list, description="Ordered list of marked points/events")
    renders: List[RenderJob] = Field(default_factory=list, description="List of generated renders for this match")
    video_url: Optional[str] = Field(None, description="Pre-signed or stream URL for the raw video")
    rendered_video_url: Optional[str] = Field(None, description="Pre-signed or stream URL for the rendered highlights video")
    preview_video_url: Optional[str] = Field(None, description="Pre-signed or stream URL for the 720p scaled-down preview video")
    preview_resolutions: Optional[Dict[str, str]] = Field(None, description="Map of resolution labels to preview URLs (e.g. 480p, 720p, original)")
    stats: Optional[dict] = Field(None, description="Computed real-time match analytics and insights")


    class Config:
        json_schema_extra = {
            "example": {
                "id": "vytxeJKJygguct7vC6Lxw",
                "name": "Jonsen vs. Ryan Lin",
                "player1": "Jonsen",
                "player2": "Ryan Lin",
                "created_at": "2026-07-14T19:48:31.123456",
                "video_filename": "vytxeJKJygguct7vC6Lxw.mp4",
                "rendered_video_filename": "vytxeJKJygguct7vC6Lxw_highlights.mp4",
                "events": [
                    {
                        "start": 12.5,
                        "end": 18.2,
                        "winner": "Jonsen",
                        "timeout_player": None,
                        "isHighlight": True,
                        "game": 1
                    },
                    {
                        "start": 25.0,
                        "end": 31.4,
                        "winner": "Ryan Lin",
                        "timeout_player": "Jonsen",
                        "isHighlight": False,
                        "game": 1
                    }
                ]
            }
        }
