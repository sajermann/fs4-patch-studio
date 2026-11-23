"""Project model: the whole mod (new leagues, teams and players).

This is contract v2: separate entity lists with stable app ids
(uid), English keys. Pydantic validates the JSON shape (types, color ranges); game rules (free ids,
ids, roster size, name characters...) live in validation.py.
from_v1() converts the older v1 contract (Portuguese keys, players nested inside teams).
"""
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from . import weblink

# project file format: bump it whenever the layout changes (older files are converted when read, and an app that
# predates the new number refuses the file instead of dropping what it does not know). 3 = teams in several leagues,
# players in several teams and the game's own entries (original_id); 4 = street kits with a list of pieces per part;
# 5 = world_tour (players of the friendly match); 6 = boots (the user's and edited game boots) and Player.boots;
# 7 = goalkeeper gloves (the user's and edited game gloves) and Player.glove; 8 = balls (the user's and edited game
# balls) and the ball of each stadium (originals.stadium_balls); 9 = created_at / updated_at of every entry (a game's
# entry, original_id set, only has updated_at: the project never created it; one saved with created_at loses it on load);
# 10 = a new player's empty birthdate means "no birth date" (before: the template's date, filled in on upgrade);
# 11 = name, credits and credits_url of a real face (copied from the face pack's manifest.json); credits_url of
# boots, gloves and balls; kit_credits / kit_credits_url of a team (one credit for its real kits); 12 = name and
# number fonts (a game font or the kit's own file), name layout, name shown or not and position table of a real kit
# (RealKit); 13 = TeamLink.hidden (a player left out of the patch in one team only: a team may have any number of
# players, at most 13 of them in the patch); 14 = Team.hidden_in_leagues (a team left out of the patch in one league
# only: a league may have any number of teams, at most builder.MAX_LEAGUE_TEAMS of them in the patch); 15 =
# Team.kit_print (name and numbers of the generic kits: colors, placements, fonts, layout, name on the back or not); 16 =
# GamePatches.ui_fonts (fonts of the game's menus: a TrueType file of the user's in place of one of the game's)
CONTRACT_VERSION = 16
NO_NATIONALITY = 0  # Player.fields['nationality'] of a player with no nationality
DEFAULT_TEMPLATE_TEAM = 112298  # generic FS4 team whose rows a new team clones (Team.template)

Channel = Annotated[int, Field(ge=0, le=255)]
RGB = tuple[Channel, Channel, Channel]
KitKind = Literal['home', 'away']
KitPart = Literal['jersey', 'shorts', 'socks']
RealKitSlot = Literal['home', 'away', 'goalkeeper']
REAL_KIT_FILES = ('thumbnail', 'jersey', 'shorts')  # image fields of a RealKit
REAL_KIT_FONT_FILES = ('name_font_file', 'number_font_file', 'shorts_number_font_file')  # its own font files
StreetPartName = Literal['top', 'bottom', 'socks']
TakerRole = Literal['penalty', 'free_kick', 'long_free_kick', 'left_corner', 'right_corner']
PlayerRef = Union[str, int]  # project player uid, or playerid of one of the game's own players
ShoeSurface = Literal['street', 'turf', 'indoor']  # pitch surfaces with a boot of their own (fsmod.boots)
BOOT_FILES = ('mesh', 'texture')  # the pack's files of a Boot (project folder paths, as the user sent them)
GloveRef = Union[str, int]  # uid of a new Glove of the project, or the code of one of the game's gloves
BallRef = Union[str, int]  # uid of a new Ball of the project, or the id of one of the game's balls
BALL_FILES = ('mesh', 'texture')  # the pack's files of a Ball (project folder paths, as the user sent them)


class Entity(BaseModel):
    model_config = ConfigDict(extra='ignore')


class Dated(Entity):
    """An entry of the project with the dates it was created and last changed (ISO 8601, UTC), set when the project
    is saved (stamp_dates). Entries saved before contract 9 have none until they change. An entry that edits one of the
    game's own (is_original) has no creation date: the project did not create it."""
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    @model_validator(mode='after')
    def _no_creation_of_originals(self):
        if self.created_at is not None and getattr(self, 'is_original', False):
            self.created_at = None  # saved (or shared) before the rule: an original was never created by the project
        return self


class League(Dated):
    uid: str
    name: str
    league_id: Optional[int] = None  # leagueid in the game (a new one, unused by the game); None = given by the build
    short_name: Optional[str] = None
    internal_name: Optional[str] = None
    sort_order: int = 6
    image: Optional[str] = None  # league image in the selector (fsmod.leaguelogo); project folder path
    wide_image: Optional[str] = None  # wide flag (shown once the league is chosen); None = image
    wide_image_fit: Literal['contain', 'cover'] = 'contain'  # whole image / fill the wide area (cropped)
    hidden: bool = False  # left out of the patch (with its teams), e.g. not ready yet
    original_id: Optional[int] = None  # the game's own league this entry edits (same leagueid); None = new
    # original league: what was loaded from the game (fsmod.original_league; its fields under `team`)
    loaded: Optional['OriginalSnapshot'] = None

    @property
    def is_original(self):
        return self.original_id is not None

    @property
    def key(self):
        """What a team names its league by: the uid of a new league, the leagueid of an original one."""
        return self.original_id if self.is_original else self.uid


class StreetPiece(BaseModel):
    """One piece a player can wear: mesh type and texture variation."""
    style: int  # top/bottom/sock_geo_type_N
    pattern: int  # *_texture_pattern_N (variation of clothes/<part>_<style>_<pattern>_cm.rx3)


class StreetPart(BaseModel):
    """One part of a street kit (teamkits): the pieces the game picks from, for each player in each match (5 slots
    for the top, 2 for bottom and socks; a shorter list repeats), and the 3 colors painted on their masks (red =
    primary, green = secondary, blue = tertiary). The colors are one set for the whole part: the game has no colors
    per slot."""
    pieces: list[StreetPiece] = Field(min_length=1)
    colors: tuple[RGB, RGB, RGB]

    @model_validator(mode='before')
    @classmethod
    def _single_piece(cls, data):
        """Projects saved before the list of pieces: style + pattern become its only piece."""
        if isinstance(data, dict) and 'pieces' not in data and 'style' in data:
            data = dict(data)
            data['pieces'] = [{'style': data.pop('style'), 'pattern': data.pop('pattern', 0)}]
        return data


class StreetKit(BaseModel):
    """Street Home/Away (teamkits kittype 0/1). A missing part keeps the template's pieces with colors derived from
    the team kit. The goalkeeper wears these pieces too, with colors the game chooses itself (nothing to edit)."""
    top: Optional[StreetPart] = None
    bottom: Optional[StreetPart] = None
    socks: Optional[StreetPart] = None


def random_street_kits(team, pool, rng):
    """{'home', 'away': StreetKit} with one random piece per part drawn from pool ({part: [{'style', 'pattern'}]},
    catalog.street_pieces_in_use) and the colors the build derives from the team's kit colors (primary = the part's
    kit color, secondary = trim: shorts use the jersey color, the others the shorts color). For a team that comes
    without street kits (a zip made by another tool: the FIFA 14-16 teams have none), so not every one wears the
    template's."""
    out = {}
    for kind in ('home', 'away'):
        kit = team.kit(kind)
        parts = {}
        for part, main, trim in (('top', kit.jersey, kit.shorts), ('bottom', kit.shorts, kit.jersey),
                                 ('socks', kit.socks, kit.shorts)):
            if pool.get(part):
                parts[part] = StreetPart(pieces=[StreetPiece(**rng.choice(pool[part]))], colors=(main, trim, main))
        out[kind] = StreetKit(**parts)
    return out


class KitColors(BaseModel):
    jersey: RGB
    shorts: RGB
    socks: RGB


class KitPrint(BaseModel):
    """Name and numbers of a generic kit (solid color + crest): the teamkits fields a RealKit also sets. None = keep
    the row's (new team: its template's; original team: the game's)."""
    name_color: Optional[RGB] = None  # jerseynamecolorr/g/b
    number_color: Optional[int] = None  # numbercolor: palette index (fsmod.kit.NUMBER_COLORS)
    shorts_number_color: Optional[int] = None  # shortsnumbercolor
    front_number: Optional[bool] = None  # jerseyfrontnumberplacementcode
    shorts_number: Optional[bool] = None  # shortsnumberplacementcode
    name_font: Optional[int] = None  # jerseynamefonttype: jerseyfonts/font_<n>.ttf
    number_font: Optional[int] = None  # numberfonttype: kitnumbers_<font>_<number_color>.rx3
    shorts_number_font: Optional[int] = None  # shortsnumberfonttype (shorts_number_color)
    name_layout: Optional[int] = None  # jerseynamelayouttype: 0 straight, 1 arc (kit.NAME_LAYOUTS)
    show_name: bool = True  # False = no name on the back (the kit's name rectangles zeroed, kit.NO_NAME)


class RealKit(BaseModel):
    """Real kit of a FIFA 14-16 pack (fsmod.kit.build_real) for one slot: PNGs in the project folder + the teamkits
    fields the pack's author tells (or the user picks). A slot without jersey or shorts is not used."""
    thumbnail: Optional[str] = None  # kit-screen thumbnail (256x256, or up to 512); None = generic one tinted with the jersey
    jersey: Optional[str] = None  # 2048x2048 (any square size)
    shorts: Optional[str] = None  # 2048x1024 (any 2:1 size)
    name_color: RGB = (255, 255, 255)  # jerseynamecolorr/g/b
    number_color: int = 1  # numbercolor: palette index (fsmod.kit.NUMBER_COLORS; 1 white, 2 black...)
    shorts_number_color: int = 1  # shortsnumbercolor
    collar: int = 0  # jerseycollargeometrytype ("collar N" in the packs)
    front_number: bool = False  # jerseyfrontnumberplacementcode (the packs bring the front without room for it)
    shorts_number: Optional[bool] = None  # shortsnumberplacementcode (number on the shorts); None = keep the row's
    # (new team: the template's, off; original team: the game's)
    # fonts (validated in game): a game font number, 'kit' = the kit's own file below (fsmod.kitfonts: the build
    # gives it a free number) or None = keep the row's (new team: the template's; original team: the game's)
    name_font: Optional[Union[int, Literal['kit']]] = None  # jerseynamefonttype: jerseyfonts/font_<n>.ttf
    number_font: Optional[Union[int, Literal['kit']]] = None  # numberfonttype: kitnumbers_<font>_<number_color>.rx3
    shorts_number_font: Optional[Union[int, Literal['kit']]] = None  # shortsnumberfonttype (shorts_number_color)
    # the kit's own fonts (project paths under fonts/): a .ttf for the name, a numbers file (10 digits, their colors
    # painted in: number_color does not change them) for the jersey and one for the shorts
    name_font_file: Optional[str] = None
    name_font_name: Optional[str] = None  # the .ttf's own name, shown in the app
    number_font_file: Optional[str] = None
    shorts_number_font_file: Optional[str] = None
    name_layout: Optional[int] = None  # jerseynamelayouttype: 0 straight, 1 arc (kit.NAME_LAYOUTS); None = the row's
    # where the name and numbers go, used when the kit is built from the PNGs (new team): False = no name on the back
    # (its rectangles zeroed; the game prints the name whatever jerseybacknameplacementcode says) ...
    show_name: bool = True
    # ... and the kit's own position table (kit.REAL_POSITIONS order: 8 rectangles u0, v0, u1, v1), e.g. the one a
    # FIFA 14 kit carries; None = kit.REAL_POSITIONS
    positions: Optional[list[tuple[float, float, float, float]]] = Field(default=None, min_length=8, max_length=8)

    @property
    def complete(self):
        return bool(self.jersey and self.shorts)


# a credits link: kept only when it is an http(s) address (fsmod.weblink.normalize; 'site.com' gets https://),
# anything else becomes None
WebLink = Annotated[Optional[str], BeforeValidator(lambda v: weblink.normalize(v) if isinstance(v, str) else None)]


class ScannedFace(BaseModel):
    """Real face from a FIFA 14 pack (fsmod.scanface): the pack's files of that face are copied into the project
    folder (scanface.PROJECT_DIR/<player uid>/, pack names) when the user picks it; the build converts them."""
    source_id: int  # id of the face in the pack (its file names)
    pack: Optional[str] = None  # pack folder it came from, for reference only
    # what the pack's manifest.json (fsmod.facepack.read_manifest) said about the face when it was picked: kept here
    # so the app shows it without the pack folder, and the player's share zip carries it. Missing = nothing known
    name: Optional[str] = None
    credits: Optional[str] = None
    credits_url: WebLink = None
    paint_scalp: bool = True  # paint the hair color on the scalp (scanface.paint_scalp). Missing = on, as older
    # versions saved it; new faces come with False (/api/facepack/use, 06/11/2026: it helps few faces and stains
    # others, e.g. the forehead of faces whose cap hangs over it, or the ears)
    # hair converter, a key of scanface.HAIR_MODES (chosen by eye in the preview). Missing = 'standard', as older
    # versions saved it; new faces come with scanface.NEW_FACE_HAIR_MODE ('volume', 12/11/2026: suits most faces)
    hair_mode: str = 'standard'
    hair_thickness: float = 0.4  # strand thickness of the 'thick' hair modes (scanface.HAIR_THICKNESS)


TeamKey = Union[str, int]  # new team uid, or teamid of one of the game's teams (edited in the project or not)


class TeamLink(BaseModel):
    """One team of a player (a teamplayerlinks row): each team has its own shirt number and position."""
    team: TeamKey
    number: Optional[int] = None  # None: new team = the template's (original player: his own); game team = a free one
    position: Optional[int] = None  # None: new team = the template's (original player: his own); game team = the
    # player's position in his first team
    # True: left out of the patch in this team only (he stays in its roster in the app; Player.hidden leaves him out
    # of every team); a game player hidden in his own game team leaves it in the patch. None (not False) = in it, so
    # the saved file only has it where it is set
    hidden: Optional[bool] = None


class OriginalPlayerSnapshot(BaseModel):
    """What the app loaded from the game when the user started editing one of its players (fsmod.original_player):
    the build only rewrites what changed."""
    player: dict = {}  # the editable Player fields as loaded (JSON, original_player.EDITABLE_FIELDS)
    images: dict[str, str] = {}  # SHA-1 of each image as loaded ('photo')


class Player(Dated):
    uid: str
    first_name: str
    last_name: str
    player_id: Optional[int] = None  # playerid in the game (a new one, unused by the game); None = given by the build
    original_id: Optional[int] = None  # the game's own player this entry edits (same playerid); None = new player
    loaded: Optional[OriginalPlayerSnapshot] = None  # original player: what was loaded from the game
    teams: list[TeamLink] = []  # clubs and national teams; none = free agent (kept only in the app)
    generic: bool = True  # generic head (appearance codes); False = scanned face (face; original player without
    # face: the game's own scanned head)
    display_name: Optional[str] = None
    jersey_name: Optional[str] = None
    template: Optional[int] = None  # playerid whose record is cloned
    height: Optional[int] = None
    weight: Optional[int] = None
    birthdate: Optional[str] = None  # YYYY-MM-DD; None = no birth date (written as day 0 since v10; before, the
    # template's date: projects older than v10 get that date filled in when upgraded)
    foot: Optional[Literal['right', 'left']] = None
    skills: dict[str, int] = {}  # ATH DEF DRI GK PAS SHO SPE (1-99), TRI (0-4), overall
    appearance: dict[str, int] = {}  # generic head codes: headtypecode, hairtypecode, haircolorcode...
    fields: dict[str, int] = {}  # any other column of the players table (advanced); nationality 0 = no nationality
    # (NO_NATIONALITY: a nationid the game does not have; tested in game, nothing breaks)
    photo: Optional[str] = None  # menu photo, image path relative to the project folder
    face: Optional[ScannedFace] = None  # used when generic is False
    # boot per pitch surface: uid of a new Boot of the project; a surface left out (or whose boot is hidden) = the
    # game boot of its appearance code (fsmod.boots.SURFACE_FIELDS; an edited game boot goes by its code there too)
    boots: dict[ShoeSurface, str] = {}
    # goalkeeper glove the user picked (Accessories tab): a new Glove's uid or a game glove's code. None = not
    # picked: gkglovetypecode stays as the appearance/template has it. A picked glove makes him a goalkeeper
    # (preferredposition1, fsmod.gloves.preferred_position): the game only shows a goalkeeper's own glove
    glove: Optional[GloveRef] = None
    hidden: bool = False  # left out of the patch (its id stays reserved), e.g. not ready yet

    @model_validator(mode='before')
    @classmethod
    def _single_team(cls, data):
        """Projects saved before players had several teams: team + number + position become the first link."""
        if isinstance(data, dict) and 'teams' not in data and {'team', 'number', 'position'} & set(data):
            data = dict(data)
            team, number, position = data.pop('team', None), data.pop('number', None), data.pop('position', None)
            data['teams'] = [{'team': team, 'number': number, 'position': position}] if team is not None else []
        return data

    @model_validator(mode='before')
    @classmethod
    def _null_fields(cls, data):
        """Shared zips (e.g. from a source with no nationalities) may send "nationality": null = no nationality;
        any other null column = not set."""
        if isinstance(data, dict) and isinstance(data.get('fields'), dict) and None in data['fields'].values():
            fields = {k: v for k, v in data['fields'].items() if v is not None}
            if 'nationality' in data['fields'] and data['fields']['nationality'] is None:
                fields['nationality'] = NO_NATIONALITY
            data = {**data, 'fields': fields}
        return data

    @property
    def shown_name(self):
        return self.display_name or f'{self.first_name} {self.last_name}'.strip()

    def link(self, team):
        """The TeamLink of team (TeamKey), or None."""
        return next((lk for lk in self.teams if lk.team == team), None)

    @property
    def is_original(self):
        return self.original_id is not None

    @property
    def ref(self):
        """What a lineup, captain or taker names this player by: the uid of a new player, the playerid of an
        original one (the game's players are named by playerid, edited or not)."""
        return self.original_id if self.is_original else self.uid


class Boot(Dated):
    """A boot of the project (fsmod.boots): a new one (pack files, a code of its own given by the build) or one of the
    game's boots the user edits (original_id = its code: new files replace the game's for every player wearing it;
    name and credits only exist in the app)."""
    uid: str
    name: str = ''
    credits: Optional[str] = None  # who made it (shown in the app only)
    credits_url: WebLink = None  # their page
    street: bool = False  # may go on the street: takes one of the few free street codes (new boots only; a game
    # boot goes on the street when its code is in boots.STREET_CODES)
    code: Optional[int] = None  # new boot: its code in the game (boots.NEW_CODES, or a free STREET_CODES one when
    # street); None or no longer valid = given by the build
    mesh: Optional[str] = None  # the pack's shoe_<id>.rx3 (project folder path, as sent)
    texture: Optional[str] = None  # the pack's shoe_<id>_0_textures.rx3
    thumbnail: Optional[str] = None  # picture in the app (image path); None = drawn from the files
    hidden: bool = False  # left out of the patch, e.g. not complete yet
    original_id: Optional[int] = None  # the game's boot this entry edits (its code); None = new boot

    @property
    def is_original(self):
        return self.original_id is not None

    @property
    def has_files(self):
        return bool(self.mesh and self.texture)


class Glove(Dated):
    """A goalkeeper glove of the project (fsmod.gloves): a new one (a pack texture file, a code of its own given by the
    build) or one of the game's gloves the user edits (original_id = its code: a new file replaces the game's for every
    goalkeeper wearing it; name and credits only exist in the app)."""
    uid: str
    name: str = ''
    credits: Optional[str] = None  # who made it (shown in the app only)
    credits_url: WebLink = None  # their page
    code: Optional[int] = None  # new glove: its code in the game (gloves.free_codes); None or no longer valid =
    # given by the build
    texture: Optional[str] = None  # the pack's gkglove_<id>_textures.rx3 (project folder path, as sent)
    thumbnail: Optional[str] = None  # picture in the app (image path); None = drawn from the file
    hidden: bool = False  # left out of the patch, e.g. not complete yet
    original_id: Optional[int] = None  # the game's glove this entry edits (its code); None = new glove

    @property
    def is_original(self):
        return self.original_id is not None

    @property
    def has_files(self):
        return bool(self.texture)


class Ball(Dated):
    """A ball of the project (fsmod.balls): a new one (pack files, an id of its own given by the build) or one of the
    game's balls the user edits (original_id = its id: new files replace the game's for every stadium using it; name
    and credits only exist in the app). Stadiums pick it in originals.stadium_balls."""
    uid: str
    name: str = ''
    credits: Optional[str] = None  # who made it (shown in the app only)
    credits_url: WebLink = None  # their page
    code: Optional[int] = None  # new ball: its id in the game (balls.free_ids); None or no longer valid = given by
    # the build
    mesh: Optional[str] = None  # the pack's ball_<id>.rx3 (project folder path, as sent)
    texture: Optional[str] = None  # the pack's ball_<id>_textures.rx3
    thumbnail: Optional[str] = None  # picture in the app (image path); None = drawn from the files
    hidden: bool = False  # left out of the patch, e.g. not complete yet
    original_id: Optional[int] = None  # the game's ball this entry edits (its id); None = new ball

    @property
    def is_original(self):
        return self.original_id is not None

    @property
    def has_files(self):
        return bool(self.mesh and self.texture)


class Lineup(BaseModel):
    """Starting lineup of one game mode (fs4lineup in data8): it seeds a new save. A mode is
    (players, goalkeeper); a team without a lineup for a mode gets the game's own pick."""
    players: Annotated[int, Field(ge=1, le=6)]  # numberofplayers
    goalkeeper: bool  # hasgoalie
    tactic: int = 1  # fs4tactics id: 0 static, 1 dynamic, 2 street (only 5 and 6 players have 0 and 2)
    starters: list[Optional[PlayerRef]] = []  # player per slot (areas of fs4playersareas); None = filled by the build
    reserves: list[PlayerRef] = []  # bench order; players left out follow in roster order
    # players: Player.ref (new player uids and/or playerids of the game's players)


class OriginalSnapshot(BaseModel):
    """What the app loaded from the game when the user started editing one of its teams (fsmod.original_team): the
    build compares the team with it and only rewrites what changed, so untouched files and rows stay the game's
    own (no DXT re-compression, the street pieces the game picks at random kept)."""
    team: dict = {}  # the editable fields as loaded (JSON, original_team/original_league.EDITABLE_FIELDS)
    images: dict[str, str] = {}  # SHA-1 of each image as loaded, by field path ('crest', 'real_kits.home.jersey'...)


class Team(Dated):
    uid: str
    name: str
    # leagues the team plays in (validated in game: one leagueteamlinks row each): uid of a new league or id of an
    # original league; empty = no league: left out of the patch (an original team is hidden in the game)
    leagues: list[Union[int, str]] = []
    # leagues of `leagues` where the team is left out of the patch (it stays in that league in the app and plays in
    # its other ones); an original team left out of every league is hidden in the game, like one without a league
    hidden_in_leagues: list[Union[int, str]] = []
    primary_color: RGB
    secondary_color: RGB
    team_id: Optional[int] = None  # teamid in the game (a new one, unused by the game); None = given by the build
    original_id: Optional[int] = None  # the game's own team this entry edits (same teamid in the game); None = new
    loaded: Optional[OriginalSnapshot] = None  # original team: what was loaded from the game (fsmod.original_team)
    short_name: Optional[str] = None
    name_10: Optional[str] = None
    name_7: Optional[str] = None
    abbreviation: Optional[str] = None
    crest: Optional[str] = None  # image path relative to the project folder
    kits: dict[KitKind, dict[KitPart, RGB]] = {}  # partial overrides of the default kit colors
    kit_print: dict[KitKind, KitPrint] = {}  # name and numbers of the generic kits (a kind left out = the row's)
    street_kits: dict[KitKind, StreetKit] = {}  # street (FS4) clothes chosen piece by piece
    use_real_kits: bool = False  # team kits from real_kits (FIFA 14-16 packs) instead of solid color + crest
    real_kits: dict[RealKitSlot, RealKit] = {}  # kept when use_real_kits is off (switching back keeps them)
    kit_credits: Optional[str] = None  # who made the real kits: one credit for the three (shown in the app only)
    kit_credits_url: WebLink = None
    template: int = DEFAULT_TEMPLATE_TEAM  # generic FS4 team whose rows are cloned (default values: players, street
    # kits)
    captain: Optional[PlayerRef] = None  # Player.ref (new player uid or the game's playerid); None = new team: first
    # player, original team: the game's
    # set pieces; a role left out = the captain, or the first outfield player when the captain is the goalkeeper
    # (original team: the game's)
    takers: dict[TakerRole, PlayerRef] = {}
    lineups: list[Lineup] = []  # starting lineup per game mode (fs4lineup); a mode without one = the game's pick
    hidden: bool = False  # left out of the patch (with its players), e.g. not ready yet

    @model_validator(mode='before')
    @classmethod
    def _one_league(cls, data):
        """Projects from before a team could be in several leagues: `league` (one, or None) becomes `leagues`."""
        if isinstance(data, dict) and 'league' in data and 'leagues' not in data:
            league = data['league']
            data = {k: v for k, v in data.items() if k != 'league'}
            data['leagues'] = [] if league is None else [league]
        return data

    @model_validator(mode='after')
    def _hidden_in_own_leagues(self):
        """hidden_in_leagues only names leagues the team plays in (a league it left is dropped), once each."""
        kept = [lg for i, lg in enumerate(self.hidden_in_leagues)
                if lg in self.leagues and lg not in self.hidden_in_leagues[:i]]
        if kept != self.hidden_in_leagues:
            self.hidden_in_leagues = kept
        return self

    def kit(self, kind):
        """Full KitColors for 'home' / 'away' (defaults derived from the team colors)."""
        p, s = tuple(self.primary_color), tuple(self.secondary_color)
        base = {'jersey': p, 'shorts': s, 'socks': p} if kind == 'home' else {'jersey': s, 'shorts': p, 'socks': s}
        base.update({k: tuple(v) for k, v in self.kits.get(kind, {}).items()})
        return KitColors(**base)

    def real_kit(self, slot):
        """The RealKit the build uses for slot, or None (generic kit; goalkeeper: the game's default)."""
        k = self.real_kits.get(slot) if self.use_real_kits else None
        return k if k and k.complete else None

    @property
    def is_original(self):
        return self.original_id is not None

    @property
    def key(self):
        """What a TeamLink names this team by: the uid of a new team, the teamid of an original one."""
        return self.original_id if self.is_original else self.uid


class OriginalChanges(BaseModel):
    """Changes to the game's own leagues, teams and stadiums; only what differs from the game."""
    hidden_leagues: list[int] = []  # leagueids taken out of the league selector (their teams are hidden too)
    hidden_teams: list[int] = []  # teamids taken out of their league
    team_locks: dict[int, bool] = {}  # teamid -> locked; only teams the game can lock (catalog.lockable_team_ids)
    stadium_locks: dict[int, bool] = {}  # stadiumid -> locked; only lockable stadiums (catalog.stadiums)
    # stadiumid (one row of stadiums: a stadium or one of its country versions) -> its ball: a new Ball's uid or a
    # game ball's id; only the rows the user changed
    stadium_balls: dict[int, BallRef] = {}


# fonts of the game's menus the user can replace (fsmod.uifonts.SLOTS: the files the menus load)
UiFontSlot = Literal['body', 'cn_bold', 'cn_regular', 'header', 'handwritten', 'courier', 'ea05_body']


class UiFont(BaseModel):
    """A TrueType file of the user's in place of one of the game's menu fonts (fsmod.uifonts)."""
    file: Optional[str] = None  # project folder path (fonts/), as the user sent it; empty = the game's font
    name: Optional[str] = None  # the file's own font name ('Family Style'), shown in the app


class GamePatches(BaseModel):
    """Optional changes to the game itself (fsmod.gamepatches, fsmod.uifonts); all off by default."""
    close_up_heads: bool = False  # players keep the close-up head, hair and eyes at any camera distance
    ui_fonts: dict[UiFontSlot, UiFont] = {}  # menu fonts replaced by the user's files; a slot left out = the game's


class FriendlyPlayer(BaseModel):
    player: Union[str, int]  # uid of a new player, or playerid of one of the game's own (Player.ref)
    mode: Literal['original', 'clone'] = 'clone'  # fsmod.world_tour says what each one means


FRIENDLY_TEAM_SIZES = {'dark': 3, 'white': 4}  # the most the game offers from each team (the user's captain is in Dark)


class WorldTour(BaseModel):
    """Players of the World Tour friendly match, whom the user can then add to the squad; places left empty get the
    game's random players. Nothing picked = the game as it is."""
    dark: list[FriendlyPlayer] = []
    white: list[FriendlyPlayer] = []

    @property
    def slots(self):
        return [*self.dark, *self.white]

    @property
    def has_clones(self):
        return any(s.mode == 'clone' for s in self.slots)


class Project(Entity):
    version: Literal[2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16] = CONTRACT_VERSION
    leagues: list[League] = []
    teams: list[Team] = []
    players: list[Player] = []
    boots: list[Boot] = []
    gloves: list[Glove] = []
    balls: list[Ball] = []
    originals: OriginalChanges = OriginalChanges()
    game_patches: GamePatches = GamePatches()
    world_tour: WorldTour = WorldTour()

    @field_validator('version')
    @classmethod
    def _current_version(cls, _version):
        return CONTRACT_VERSION  # older layouts are converted by the entities' validators: saved as the current one

    @property
    def new_players(self):
        return [p for p in self.players if not p.is_original]

    @property
    def original_players(self):
        """Entries that edit the game's own players (Player.original_id)."""
        return [p for p in self.players if p.is_original]

    def roster(self, team):
        """The project's players of a team (TeamKey: new team uid or the game's teamid), in project order; hidden in
        the team or not (visible() takes those out)."""
        return [p for p in self.players if p.link(team)]

    def hidden_in(self, team):
        """Player.ref of the project's players left out of the patch in a team: hidden there, or hidden players."""
        return {p.ref for p in self.players if (lk := p.link(team)) and (lk.hidden or p.hidden)}

    @property
    def new_teams(self):
        return [t for t in self.teams if not t.is_original]

    @property
    def new_leagues(self):
        return [lg for lg in self.leagues if not lg.is_original]

    @property
    def original_leagues(self):
        """Entries that edit the game's own leagues (League.original_id)."""
        return [lg for lg in self.leagues if lg.is_original]

    @property
    def original_teams(self):
        """Entries that edit the game's own teams (Team.original_id)."""
        return [t for t in self.teams if t.is_original]

    def visible(self):
        """The project without what the user hid: hidden leagues (and their teams), hidden teams (and their
        players), teams hidden in one league (out of that league only) and hidden players. This is what goes into the patch and what is validated."""
        leagues = [lg for lg in self.leagues if not lg.hidden]
        hidden_leagues = {lg.uid for lg in self.leagues if lg.hidden}
        teams = []
        for t in self.teams:
            kept = [lg for lg in t.leagues if lg not in hidden_leagues]
            # left out: hidden, every league hidden, or a new team without a league (an original one is hidden in
            # the game by the build)
            if t.hidden or (t.leagues and not kept) or (not kept and not t.is_original):
                continue
            shown = [lg for lg in kept if lg not in t.hidden_in_leagues]  # hidden in a league: not in it in the patch
            if kept and not shown and not t.is_original:  # hidden in every league (a game team is hidden in the game)
                continue
            teams.append(t if len(shown) == len(t.leagues) and not t.hidden_in_leagues
                         else t.model_copy(update={'leagues': shown, 'hidden_in_leagues': []}))
        left_out = {t.uid for t in self.teams if not t.is_original} - {t.uid for t in teams}
        players = []
        for p in self.players:
            links = [lk for lk in p.teams if lk.team not in left_out]
            if p.hidden or (p.teams and not links):  # every team of the player is hidden
                continue
            shown = [lk for lk in links if not lk.hidden]  # hidden in a team: not in that team in the patch
            if links and not shown and not p.is_original:  # hidden in every team (a game player leaves them)
                continue
            players.append(p if len(shown) == len(p.teams) else p.model_copy(update={'teams': shown}))
        left_out_players = {p.uid for p in self.players if not p.is_original} - {p.uid for p in players}
        world_tour = WorldTour(**{side: [s for s in getattr(self.world_tour, side) if s.player not in left_out_players]
                                  for side in FRIENDLY_TEAM_SIZES})
        boots = [b for b in self.boots if not b.hidden]  # a player's surface with a hidden boot keeps his code
        gloves = [g for g in self.gloves if not g.hidden]  # a player with a hidden glove keeps his code
        balls = [b for b in self.balls if not b.hidden]  # a stadium with a hidden ball keeps the game's
        return self.model_copy(update={'leagues': leagues, 'teams': teams, 'players': players, 'world_tour': world_tour,
                                       'boots': boots, 'gloves': gloves, 'balls': balls})

    def boot(self, uid):
        return next((b for b in self.boots if b.uid == uid), None)

    def glove(self, uid):
        return next((g for g in self.gloves if g.uid == uid), None)

    def ball(self, uid):
        return next((b for b in self.balls if b.uid == uid), None)

    def to_json(self):
        return self.model_dump(mode='json', exclude_none=True)


ENTRY_LISTS = ('leagues', 'teams', 'players', 'boots', 'gloves', 'balls')  # the project's lists of Dated entries
DATE_FIELDS = {'created_at', 'updated_at'}


def iso_date(value):
    """`value` when it is an ISO 8601 date text (a date read from a shared zip), else None."""
    import datetime
    if not isinstance(value, str) or not value:
        return None
    try:
        datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return value


def stamp_dates(previous, project, now):
    """Dates of the entries of `project` about to be saved over `previous` (the saved one), `now` an ISO 8601 text:
    an entry new to the project keeps the dates it brings (an imported one) or is created now (or when it was changed,
    if it brings only that date); one whose content changed is updated now (and keeps its creation date; entries
    from before contract 9 have none). An entry of the game's own (is_original) only gets updated_at: never created."""
    for kind in ENTRY_LISTS:
        before = {e.uid: e for e in getattr(previous, kind)}
        for entry in getattr(project, kind):
            old = before.get(entry.uid)
            original = getattr(entry, 'is_original', False)  # a game's entry: changed, never created by the project
            if old is None:
                # one that brings only the date it was changed (shared before it had a creation date) was created
                # then at the latest: never created after it was changed
                entry.created_at = None if original else entry.created_at or entry.updated_at or now
                entry.updated_at = entry.updated_at or entry.created_at or now
            elif entry.model_dump(mode='json', exclude=DATE_FIELDS) != old.model_dump(mode='json', exclude=DATE_FIELDS):
                entry.created_at = None if original else entry.created_at or old.created_at
                entry.updated_at = now
            else:
                entry.created_at, entry.updated_at = None if original else old.created_at, old.updated_at


def load(data):
    """Project from a v1 or v2 dict."""
    if data.get('versao') == 1:
        return from_v1(data)
    return Project.model_validate(data)


# ---------------------------------------------------------------- contract v1
V1_KIT_PARTS = {'camisa': 'jersey', 'calcao': 'shorts', 'meiao': 'socks'}


def from_v1(data):
    """Project from a v1 dict."""
    if data.get('versao') != 1:
        raise ValueError('v1 project expected ("versao": 1)')
    leagues, teams, players = [], [], []
    league_uids = {}
    for i, lg in enumerate(data.get('ligas', []), 1):
        uid = f'lg_{i:02d}'
        league_uids[int(lg['id'])] = uid
        leagues.append(League(
            uid=uid, name=lg['nome'], short_name=lg.get('nome_curto'),
            internal_name=lg.get('nome_interno'), sort_order=lg.get('ordem', 6)))
    player_n = 0
    for i, tm in enumerate(data.get('times', []), 1):
        uid = f'tm_{i:02d}'
        player_uids = []
        for j in tm.get('jogadores', []):
            player_n += 1
            puid = f'jg_{player_n:02d}'
            player_uids.append(puid)
            players.append(Player(
                uid=puid, teams=[TeamLink(team=uid, number=j.get('numero'), position=j.get('posicao'))],
                first_name=j['nome'], last_name=j['sobrenome'],
                display_name=j.get('exibido'), jersey_name=j.get('camisa_nome'), template=j.get('molde'),
                height=j.get('altura'), weight=j.get('peso'), birthdate=j.get('nascimento'),
                foot={'canhoto': 'left', 'destro': 'right'}.get(j.get('pe')),
                skills=dict(j.get('habilidades', {})), fields=dict(j.get('campos', {}))))
        league = int(tm['liga'])
        kits = {kind: {V1_KIT_PARTS[k]: tuple(v) for k, v in parts.items()}
                for kind, parts in tm.get('uniformes', {}).items()}
        captain = int(tm.get('capitao', 0))
        teams.append(Team(
            uid=uid, name=tm['nome'], leagues=[league_uids.get(league, league)],
            primary_color=tuple(tm['cor_principal']), secondary_color=tuple(tm['cor_secundaria']),
            short_name=tm.get('nome_curto'), name_10=tm.get('nome_10'),
            name_7=tm.get('nome_7'), abbreviation=tm.get('sigla'), crest=tm.get('escudo'), kits=kits,
            template=int(tm.get('molde', 112298)),
            captain=player_uids[captain] if captain < len(player_uids) else None))
    return Project(leagues=leagues, teams=teams, players=players)
