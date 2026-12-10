"""FastAPI app of the modding tool. Run: python -m fsapi (from backend) or start.bat."""
import datetime
import errno
import io
import logging
import os
import struct
import threading
import time

from fastapi import FastAPI, File, Form, HTTPException, Path, Query, UploadFile
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

from . import settings  # noqa: F401  (puts core on sys.path)
from .messages import issue_json
from . import diagnostics, game_setup
from .activity import Activity
from .ball_service import BallService, BallZipError
from .boot_service import BootService, BootZipError
from .glove_service import GloveService, GloveZipError
from .dialogs import browse_folder, open_file, save_file
from .faces import FaceError, FaceService
from .notifications import KINDS as notification_kinds, NewNotification, NotificationStore, ReadState, Selection
from .original_images import OriginalImages
from .share_service import ShareService, ShareZipError
from .patch_service import InstallError, build_patch, export_patch, install, installed_state, patch_status, uninstall
from .project_store import BackupError, ProjectFileError, ProjectStore, file_slug, migrate_folder
from fsmod import (appearance_thumbs, balls, boots, buildcache, builder, fifapackage, gloves, kit, kitfonts,
                   kitprint, model, original_league, original_player, original_team, photo, player_generator, preview,
                   scanface, uifonts, validation, workers)
from fsmod.catalog import SKILLS, Catalog
from fsmod.game import GameSources, default_original_files, default_patch_dir

log = logging.getLogger('fsapi')

UID_PATTERN = r'^[A-Za-z0-9_-]+$'  # project uids: used as folder names
NO_CACHE = {'Cache-Control': 'no-cache'}  # project images keep their name when replaced: always revalidate

INSTALL_ERROR_TEXT = {
    'game_dir_invalid': 'Configure a pasta do ReStreet ou selecione GameData do Street12-NX (ou a raiz do cartão SD).',
    'switch_export_only': 'Para Street12-NX, exporte o ZIP e copie a pasta switch para a raiz do cartão SD.',
    'patch_missing': 'Gere o patch primeiro.',
    'game_running': 'Feche o jogo antes.',
    'save_dir_invalid': 'Configure a pasta do save (…\\fifastreet\\<perfil>\\4541097B).',
    'disk_full': 'Falta espaço no disco do jogo para instalar o patch.',
    'not_installed': 'Não há patch do app instalado nesse jogo.',
}


def now_iso():
    """The current time as the project dates keep it (ISO 8601, UTC, seconds)."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def remove_quietly(path):
    """Deletes a temporary file; a file still in use (Windows) is left for the next run to replace."""
    try:
        os.remove(path)
    except OSError:
        pass


class AppState:
    """Process-wide state; the catalog is rebuilt only when the original files change."""

    def __init__(self, original_files=None, patch_dir=None, config_path=None):
        self.config_path = config_path
        self.config = settings.load_config(config_path)
        self._lock = threading.Lock()
        self.activity = Activity()  # what the opening screen shows (GET /api/startup)
        self.patch_dir = patch_dir or default_patch_dir()
        self.load_game(original_files or default_original_files())
        self.upgrade_project()
        self.build_lock = threading.Lock()
        self.build_progress = {'running': False}  # last/current build, read by GET /api/patch/progress
        self.install_progress = {'running': False}  # last/current install or uninstall (GET /api/patch/install/progress)
        # last/current backup download or restore (GET /api/project/backup/progress); one at a time
        self.backup_progress = {'running': False}
        self.backup_lock = threading.Lock()
        self.build_cancel = threading.Event()  # set by POST /api/patch/build/cancel: the build stops at its next check
        self.notifications = NotificationStore(os.path.join(
            os.path.dirname(os.path.abspath(self.config_path or settings.CONFIG_PATH)), 'notifications.json'))

    def load_game(self, folder):
        """(Re)reads the originals folder: after importing originals nothing cached from the old files stays."""
        self.game = GameSources(folder)
        prints = os.path.join(os.path.dirname(os.path.abspath(self.config_path or settings.CONFIG_PATH)),
                              'originals_fingerprints.json')
        self.originals = game_setup.Originals(folder, prints)
        self.faces = FaceService(self.game, os.path.join(os.path.dirname(prints), 'cache'))
        self.original_images = OriginalImages(self.game, os.path.join(os.path.dirname(prints), 'cache'))
        self.boots = BootService(self.game, os.path.join(os.path.dirname(prints), 'cache'))
        self.gloves = GloveService(self.game, os.path.join(os.path.dirname(prints), 'cache'))
        self.balls = BallService(self.game, os.path.join(os.path.dirname(prints), 'cache'))
        self.shares = ShareService(os.path.join(os.path.dirname(prints), 'cache'),
                                   street_pool=lambda: self.catalog().street_pieces_in_use, game=self.game,
                                   rules=lambda: fifapackage.Rules.from_catalog(self.catalog()))
        self.build_cache_dir = os.path.join(os.path.dirname(prints), 'cache', 'build')  # fsmod.buildcache
        self._catalog = None

    def upgrade_project(self):
        """Projects of older versions of the app: the default folder moved from <repo>/projeto to the app data
        (settings.DEFAULT_PROJECT_DIR) and projeto.json became database.json."""
        if self.config.project_dir == settings.DEFAULT_PROJECT_DIR:
            moved = migrate_folder(settings.LEGACY_PROJECT_DIR, self.config.project_dir)
            if moved and os.path.exists(self.config_path or settings.CONFIG_PATH):
                settings.save_config(self.config, self.config_path)
        try:
            self.store.upgrade(self.absorb_game_links)
        except ProjectFileError as e:  # the app still opens: loading the project shows the error (GET /api/project)
            log.error('project not upgraded: %s', e)
        except Exception:
            log.exception('project not upgraded')

    def absorb_game_links(self, data):
        """Projects from before the game's players had entries of their own (game players in a team, "replaces"):
        entries for the game's players they mention (original_player.absorb_game_links). Needs the original files."""
        def load_player(playerid):
            uid = 'u' + os.urandom(6).hex()  # starts with a letter: an all-digit address names a game id
            pl = original_player.load(self.game, self.catalog(), playerid, uid, self.store.save_image)
            return pl.model_dump(mode='json', exclude_none=True)
        restored = original_team.restore_street_slots(data, self.catalog().db)
        absorbed = original_player.absorb_game_links(data, load_player)
        dated = self.catalog().fill_template_birthdates(data)  # before v10 an empty birth date = the template's
        return absorbed or restored or dated

    @property
    def store(self):
        return ProjectStore(self.config.project_dir)

    def catalog(self):
        missing = self.game.missing_files()
        if missing:
            raise HTTPException(409, {'code': 'original_files_missing', 'missing': missing,
                                      'message': 'Faltam os arquivos originais do jogo: faça a configuração inicial.'})
        with self._lock:
            if self._catalog is None:
                self._catalog = Catalog(self.game)
            return self._catalog


def create_app(state=None):
    state = state or AppState()
    app = FastAPI(title='FS4 Patch Studio')
    app.state.fsmod = state

    def log_file():
        path = os.path.join(settings.LOG_DIR, 'backend.log')
        return path if os.path.isfile(path) else None

    @app.exception_handler(Exception)
    def unexpected_error(request, exc):
        """Any error the routes do not handle: JSON the UI can show (the traceback still goes to the log). Disk full
        and files the app may not write (open in another program, blocked by an antivirus) get a code of their own."""
        code = 'internal_error'
        if isinstance(exc, OSError):
            if exc.errno == errno.ENOSPC:
                code = 'no_disk_space'
            elif exc.errno in (errno.EACCES, errno.EPERM) or getattr(exc, 'winerror', None) in (5, 32, 33):
                code = 'file_access_denied'
        return JSONResponse(status_code=500, content={'detail': {
            'code': code, 'error': f'{type(exc).__name__}: {exc}', 'path': getattr(exc, 'filename', None),
            'log_file': log_file()}})

    @app.exception_handler(ProjectFileError)
    def project_file_error(request, exc):
        """database.json that cannot be opened: the reason, the file and the log (the file is left as it is)."""
        log.error('%s %s: %s', request.method, request.url.path, exc)
        return JSONResponse(status_code=409, content={'detail': {
            'code': exc.code, 'error': exc.detail, 'path': exc.path, 'log_file': log_file()}})

    @app.exception_handler(HTTPException)
    async def expected_error(request, exc):
        """Errors the routes raise on purpose: the ones with a code go to the log too (what the user saw)."""
        if isinstance(exc.detail, dict) and exc.detail.get('code'):
            log.warning('%s %s -> %s %s', request.method, request.url.path, exc.status_code,
                        {k: v for k, v in exc.detail.items() if k != 'issues'})
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        log.warning('%s %s -> 422 invalid request: %s', request.method, request.url.path, str(exc.errors())[:2000])
        return await request_validation_exception_handler(request, exc)

    def issues_for(project, raw=False):
        issues = validation.validate(project, state.catalog(), state.store.folder)
        return issues if raw else [issue_json(i) for i in issues]

    def untouched_uids(project):
        """Uids of the original league/team/player entries still exactly as loaded from the game (opened, nothing
        changed): the UI shows them as originals and saving drops them."""
        c, folder = state.catalog(), state.store.folder
        return ([lg.uid for lg in project.leagues if lg.is_original and original_league.untouched(lg, folder)]
                + [t.uid for t in project.teams if t.is_original and original_team.untouched(t, folder, c)]
                + [p.uid for p in project.players if p.is_original and original_player.untouched(p, folder, c)]
                + [b.uid for b in project.boots if boots.untouched(b)]
                + [g.uid for g in project.gloves if gloves.untouched(g)]
                + [b.uid for b in project.balls if balls.untouched(b)])

    def state_of(project, untouched=True, phase=None):
        """What the UI shows next to the project: issues, inherited values, untouched original entries and the
        game's teams whose squad the project changes (shown as edited too). phase: an Activity phase callback."""
        phase = phase or (lambda *_, **__: None)
        counts = {'leagues': len(project.leagues), 'teams': len(project.teams), 'players': len(project.players)}
        phase('game_data')
        c = state.catalog()
        phase('checking', **counts)
        issues = issues_for(project)
        phase('defaults', players=counts['players'])
        defaults = c.player_defaults(project)
        phase('originals', **counts)
        untouched_list = untouched_uids(project) if untouched else []
        phase('squads', teams=counts['teams'])
        return {'issues': issues, 'defaults': defaults, 'untouched': untouched_list,
                'changed_squads': original_player.changed_squads(project, c),
                'changed_leagues': original_league.changed_teams(project, c)}

    # ---------------------------------------------------------------- status / config
    def setup_state():
        """What the first-run screen needs: done when the originals are official, the game and save folders are set
        and the current notice was accepted. Cheap (only changed files are hashed again)."""
        cfg, originals = state.config, state.originals.state()
        custom = game_setup.is_street12_nx_game(cfg.game_dir)
        reasons = [r for r, bad in (('originals', not originals['verified']),
                                    ('game_dir', not game_setup.is_game_root(cfg.game_dir)),
                                    ('save_dir', not custom and not game_setup.is_save_dir(cfg.save_dir)),
                                    ('terms', cfg.terms_version != game_setup.TERMS_VERSION)) if bad]
        version = 'Street12-NX v0.91.0' if custom else (game_setup.restreet_version(cfg.game_dir) if cfg.game_dir else None)
        return {'required': bool(reasons), 'reasons': reasons, 'terms_version': game_setup.TERMS_VERSION,
                'originals': originals,
                'game': {'version': version, 'tested': version in game_setup.TESTED_VERSIONS,
                         'custom': custom,
                         'tested_versions': list(game_setup.TESTED_VERSIONS), **installed_state(cfg.game_dir)}}

    @app.get('/api/startup')
    def startup():
        """What the backend is doing now (fsapi.activity): the opening screen polls it while it waits."""
        return {'tasks': state.activity.snapshot()}

    @app.get('/api/status')
    def status():
        with state.activity.task('status') as phase:
            phase('checking')
            return status_body()

    def status_body():
        store = state.store
        return {'desktop': settings.FROZEN,  # the packaged app: the interface leaves out the development hints
                'original_files': {'folder': state.game.folder, 'missing': state.game.missing_files()},
                'config': state.config.model_dump(),
                'setup': setup_state(),
                'project': {'path': store.path, 'exists': store.exists()},
                'patch': {'folder': state.patch_dir, **patch_status(store, state.patch_dir)}}

    # ---------------------------------------------------------------- first-run setup
    class GameDir(BaseModel):
        game_dir: str

    @app.post('/api/setup/check')
    def setup_check(req: GameDir):
        """Checks a game folder the user picked (hashes the 12 files: a few seconds, longer on a hard disk) and
        guesses the save folder."""
        result = game_setup.check_game(req.game_dir)
        result['originals'] = state.originals.state()
        result['save_dir_guess'] = game_setup.guess_save_dir()
        return result

    class SetupRequest(BaseModel):
        game_dir: str
        save_dir: str
        face_pack_dirs: list[str] = []
        terms_version: int
        build_cores: int | None = None  # brought into range by settings.Config
        build_memory_percent: int | None = None

    @app.post('/api/setup/apply')
    def setup_apply(req: SetupRequest):
        """Saves the first-run choices. The app's originals are imported from the game only when the app does not
        have them verified yet, and only if the game's files are the official ones."""
        def fail(code, message, **extra):
            raise HTTPException(409, {'code': code, 'message': message, **extra})
        if req.terms_version != game_setup.TERMS_VERSION:
            fail('terms_not_accepted', 'Aceite o aviso para continuar.')
        if not game_setup.is_game_root(req.game_dir):
            fail('game_dir_invalid', INSTALL_ERROR_TEXT['game_dir_invalid'])
        checked = game_setup.check_game(req.game_dir)
        if not checked.get('custom') and not game_setup.is_save_dir(req.save_dir):
            fail('save_dir_invalid', 'Pasta do save não encontrada: abra o jogo uma vez (ele cria a pasta) e indique '
                                     'a pasta 4541097B dentro de Documentos\\fifastreet\\<perfil>.')
        face_pack_dirs = [f for f in req.face_pack_dirs if f.strip()]
        for folder in face_pack_dirs:
            faces_call(state.faces.parts, folder)
        if not checked['accepted']:  # another mod (or a patch copied by hand): the app could not undo it
            fail('game_files_not_official', 'Os arquivos não correspondem a uma base limpa compatível do ReStreet ou '
                 'Street12-NX (o jogo pode já ter outro mod ou patch copiado à mão). Use uma cópia limpa e verifique '
                 'novamente.',
                 files={k: v for k, v in checked['files'].items() if v != 'ok'})
        imported = []
        if checked.get('custom'):
            # The clean ReStreet files are already in the app's private originals folder. Refresh the exact
            # Street12 data1 pair even when those originals were previously verified as the PC version.
            imported = state.originals.import_from(req.game_dir, force=game_setup.DATA1_FILES)
            state.load_game(state.game.folder)
        elif not state.originals.state()['verified']:
            if not checked['official']:
                fail('game_files_not_official', 'O app ainda não tem os arquivos originais e este jogo está com o patch '
                     'do app: desinstale-o (ou use uma instalação limpa do ReStreet).')
            imported = state.originals.import_from(req.game_dir)
            state.load_game(state.game.folder)
        state.config = state.config.model_copy(update={
            'game_dir': req.game_dir,
            'save_dir': req.save_dir if game_setup.is_save_dir(req.save_dir) else None,
            'face_pack_dirs': face_pack_dirs,
            'terms_version': req.terms_version, 'build_cores': req.build_cores,
            'build_memory_percent': req.build_memory_percent})
        settings.save_config(state.config, state.config_path)
        return {'imported': imported, 'setup': setup_state()}

    @app.post('/api/dialog/folder')
    def dialog_folder(initial: str | None = None):
        """Windows folder picker on the user's machine; {'folder': path or None (cancelled)}."""
        return {'folder': browse_folder(initial)}

    @app.get('/api/config')
    def get_config():
        return state.config.model_dump()

    @app.get('/api/machine')
    def machine():
        """What the build may use on this machine (fsmod.workers.describe): cores and memory the system reports (None
        when it does not), the defaults and the workers the saved settings give."""
        return workers.describe(state.config.build_cores, state.config.build_memory_percent)

    @app.put('/api/config')
    def put_config(config: settings.Config):
        # the language changes only through PUT /api/config/language: the screens send back the config they loaded,
        # which may hold the language from before the user switched it
        config = config.model_copy(update={'language': state.config.language})
        state.config = config
        settings.save_config(config, state.config_path)
        return config.model_dump()

    class LanguageRequest(BaseModel):
        language: settings.Language

    @app.put('/api/config/language')
    def put_language(req: LanguageRequest):
        """The interface language the user picked; new notifications are written in it."""
        if state.config.language != req.language:
            state.config = state.config.model_copy(update={'language': req.language})
            settings.save_config(state.config, state.config_path)
        return state.config.model_dump()

    # ---------------------------------------------------------------- notifications
    @app.get('/api/notifications')
    def list_notifications(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                           kind: str | None = None, state_filter: ReadState = Query('all', alias='state')):
        """One page of the notifications, newest first: {total (matching the filters), unread (all), items}."""
        if kind is not None and kind not in notification_kinds:
            raise HTTPException(422, {'code': 'invalid_kind', 'message': f'Tipo inválido: {kind}'})
        return state.notifications.page(offset, limit, kind, state_filter)

    @app.get('/api/notifications/{nid}')
    def get_notification(nid: int):
        found = state.notifications.get(nid)
        if found is None:
            raise HTTPException(404, {'code': 'notification_not_found', 'message': 'Notificação não encontrada.'})
        return found

    @app.post('/api/notifications')
    def add_notification(req: NewNotification):
        return state.notifications.add(req, state.config.language)

    @app.post('/api/notifications/read')
    def read_notifications(sel: Selection, read: bool = True):
        """Marks the selection read (?read=false: unread again)."""
        return {'changed': state.notifications.mark(sel, read), 'unread': state.notifications.unread_count()}

    @app.post('/api/notifications/delete')
    def delete_notifications(sel: Selection):
        return {'deleted': state.notifications.delete(sel), 'unread': state.notifications.unread_count()}

    # ---------------------------------------------------------------- project
    def load_project():
        """The saved project (older ones converted: AppState.absorb_game_links)."""
        return state.store.load(state.absorb_game_links)

    @app.get('/api/project')
    def get_project():
        with state.activity.task('project') as phase:
            path = state.store.path
            size = os.path.getsize(path) if os.path.isfile(path) else 0
            phase('reading', size_mb=round(size / 2 ** 20, 1))
            project = load_project()
            extra = state_of(project, phase=phase)
            phase('sending', size_mb=round(size / 2 ** 20, 1))
            return {'project': project.to_json(), **extra}

    @app.put('/api/project')
    def put_project(project: model.Project):
        drop = set(untouched_uids(project))  # opened originals with nothing changed stay the game's
        project.leagues = [lg for lg in project.leagues if lg.uid not in drop]
        project.teams = [t for t in project.teams if t.uid not in drop]
        project.players = [p for p in project.players if p.uid not in drop]
        project.boots = [b for b in project.boots if b.uid not in drop]
        project.gloves = [g for g in project.gloves if g.uid not in drop]
        project.balls = [b for b in project.balls if b.uid not in drop]
        try:
            previous = load_project()
        except ProjectFileError:
            previous = model.Project()  # the file on disk cannot be read: every entry counts as new
        model.stamp_dates(previous, project, now_iso())
        state.store.save(project)
        return {'project': project.to_json(), **state_of(project, untouched=False),
                'patch': patch_status(state.store, state.patch_dir)}

    BACKUP_ERROR_TEXT = {
        'not_a_zip': 'O arquivo não é um zip.',
        'no_database': 'O zip não tem o database.json do projeto.',
        'unsafe_path': 'O zip tem caminhos inválidos.',
        'no_space': 'Não há espaço livre no disco do projeto para restaurar este backup.',
        'invalid_database': 'O database.json do zip não tem o formato de um projeto.',
    }

    def backup_name():
        return f'fifa-street-mod-backup-{datetime.date.today().isoformat()}.zip'

    def backup_zip_path():
        """Where the backup being downloaded is written, beside the project folder (it can be big: never in memory)."""
        return os.path.abspath(state.store.folder) + '.download.zip'

    def take_backup_lock():
        if not state.backup_lock.acquire(blocking=False):
            raise HTTPException(409, {'code': 'backup_busy', 'message': 'Já há um backup em andamento.'})

    def new_backup_progress(action):
        """state.backup_progress for a new download ('export') or restore: phase, files done/total and the current
        one, bytes, clock; `ready` = the zip of a download can be fetched; `error` = what failed (code + text)."""
        prog = state.backup_progress = {'running': True, 'action': action, 'phase': None, 'done': 0, 'total': 0,
                                        'name': None, 'bytes_done': 0, 'bytes_total': 0, 'started_at': time.time(),
                                        'finished_at': None, 'ready': False, 'error': None}

        def progress(phase, done=0, total=0, name=None, bytes_done=0, bytes_total=0):
            prog.update(phase=phase, name=name)
            if total:
                prog.update(done=done, total=total, bytes_done=bytes_done, bytes_total=bytes_total)
        return prog, progress

    @app.get('/api/project/backup')
    def project_backup():
        """Zip of the project folder (database.json + images + faces) in one request. The screen uses
        POST /api/project/backup/start instead, which shows the progress."""
        take_backup_lock()
        path = backup_zip_path()
        try:
            state.store.write_backup(path)
        finally:
            state.backup_lock.release()
        return FileResponse(path, media_type='application/zip', filename=backup_name(),
                            background=BackgroundTask(remove_quietly, path))

    @app.post('/api/project/backup/start')
    def project_backup_start():
        """Starts writing the backup zip in the background; the screen follows GET /api/project/backup/progress and
        then downloads GET /api/project/backup/file."""
        take_backup_lock()
        prog, progress = new_backup_progress('export')
        path = backup_zip_path()

        def run():
            try:
                remove_quietly(path)
                state.store.write_backup(path, progress=lambda done, total, name, b, bt:
                                         progress('zipping', done, total, name, b, bt))
                prog.update(ready=True)
            except Exception as e:
                log.exception('project backup failed')
                remove_quietly(path)
                code = 'no_disk_space' if isinstance(e, OSError) and e.errno == errno.ENOSPC else 'internal_error'
                prog.update(error={'code': code, 'error': f'{type(e).__name__}: {e}'})
            finally:
                prog.update(running=False, finished_at=time.time())
                state.backup_lock.release()
        threading.Thread(target=run, name='project-backup', daemon=True).start()
        return {'started': True}

    @app.get('/api/project/backup/progress')
    def project_backup_progress():
        """Where the current (or last) backup download or restore is: phase, files done/total, bytes, clock."""
        prog = dict(state.backup_progress)
        if prog.get('started_at'):
            prog['elapsed'] = round((prog['finished_at'] or time.time()) - prog['started_at'], 1)
        return prog

    @app.get('/api/project/backup/file')
    def project_backup_file():
        """The zip written by POST /api/project/backup/start, as a download; removed once sent."""
        path = backup_zip_path()
        if not state.backup_progress.get('ready') or not os.path.isfile(path):
            raise HTTPException(404, {'code': 'backup_not_ready', 'message': 'O backup não está pronto.'})
        state.backup_progress['ready'] = False
        return FileResponse(path, media_type='application/zip', filename=backup_name(),
                            background=BackgroundTask(remove_quietly, path))

    @app.post('/api/project/restore')
    def project_restore(file: UploadFile = File(...)):
        """Replaces the project with a backup zip (GET /api/project/backup); its steps go to
        GET /api/project/backup/progress (the upload itself is measured by the screen)."""
        take_backup_lock()
        prog, progress = new_backup_progress('restore')
        try:
            state.store.restore_backup(file.file, progress=progress)
        except BackupError as e:
            prog.update(error={'code': 'invalid_backup', 'reason': e.code})
            raise HTTPException(400, {'code': 'invalid_backup', 'reason': e.code, 'message': BACKUP_ERROR_TEXT[e.code]})
        except Exception as e:
            prog.update(error={'code': 'internal_error', 'error': f'{type(e).__name__}: {e}'})
            raise
        finally:
            prog.update(running=False, finished_at=time.time())
            state.backup_lock.release()
        return get_project()

    @app.post('/api/project/validate')
    def validate_project(project: model.Project):
        """Issues of a draft + the values each player inherits from its template player (see state_of)."""
        return state_of(project)

    @app.post('/api/teams/{uid}/generate-players')
    def generate_players(uid: str, project: model.Project):
        """Players that complete the roster of a new team of the draft (the client adds them to it)."""
        if not any(t.uid == uid for t in project.new_teams):
            raise HTTPException(404, {'code': 'team_not_found', 'message': f'Time novo {uid} não existe no projeto.'})
        players = player_generator.generate(project, uid, state.catalog())
        return [p.model_dump(mode='json', exclude_none=True) for p in players]

    # ---------------------------------------------------------------- originals (read-only)
    @app.get('/api/originals/leagues')
    def original_leagues():
        with state.activity.task('game_data') as phase:
            phase('leagues')
            return state.catalog().leagues

    @app.get('/api/originals/teams')
    def original_teams(league: int | None = None):
        with state.activity.task('game_data') as phase:
            phase('teams')
            teams = state.catalog().teams
        images = state.original_images
        return [{**t, 'crest': images.has_crest(t['id'])} for t in teams if league is None or t['league'] == league]

    @app.post('/api/originals/leagues/{leagueid}/edit')
    def edit_original_league(leagueid: int, uid: str = Query(pattern=UID_PATTERN)):
        """Starts editing an original league: its images (the flags of its country) go into the project as
        provisional images and the League comes back filled with what the game has (League.original_id)."""
        c = state.catalog()
        if original_league.editable(c, leagueid) is None:
            raise HTTPException(404, {'code': 'original_league_not_found',
                                      'message': f'Liga {leagueid} não é uma liga original editável.'})
        lg = original_league.load(state.game, c, leagueid, uid, state.store.save_image)
        return lg.model_dump(mode='json', exclude_none=True)

    @app.post('/api/originals/teams/{teamid}/edit')
    def edit_original_team(teamid: int, uid: str):
        """Starts editing an original team: its crest and kits go into the project as provisional images and the
        Team comes back filled with what the game has (Team.original_id; the client adds it to the draft)."""
        c = state.catalog()
        if teamid not in c.team_ids:
            raise HTTPException(404, {'code': 'original_team_not_found', 'message': f'Time {teamid} não existe.'})
        tm = original_team.load(state.game, c, teamid, uid, state.store.save_image)
        return tm.model_dump(mode='json', exclude_none=True)

    @app.get('/api/originals/teams/{teamid}/squad')
    def original_squad(teamid: int):
        """The game's own squad of an original team (playerid, number, position): restoring an edited original team
        puts it back (who left returns, who joined leaves)."""
        c = state.catalog()
        if teamid not in c.team_ids:
            raise HTTPException(404, {'code': 'original_team_not_found', 'message': f'Time {teamid} não existe.'})
        return c.squad(teamid)

    @app.post('/api/originals/players/{playerid}/edit')
    def edit_original_player(playerid: int, uid: str = Query(pattern=UID_PATTERN)):
        """Starts editing one of the game's players: his photo goes into the project as a provisional image and the
        Player comes back filled with what the game has (Player.original_id; the client adds it to the draft)."""
        c = state.catalog()
        if playerid not in c.players_by_id:
            raise HTTPException(404, {'code': 'original_player_not_found', 'message': f'Jogador {playerid} não existe.'})
        pl = original_player.load(state.game, c, playerid, uid, state.store.save_image)
        return pl.model_dump(mode='json', exclude_none=True)

    @app.get('/api/originals/stadiums')
    def original_stadiums():
        """Every stadium of the game (catalog.all_stadiums): its country versions with their balls, the match setups
        that offer it and the lock of the ones the game can lock."""
        with state.activity.task('game_data') as phase:
            phase('stadiums')
            return state.catalog().all_stadiums

    @app.get('/api/originals/players')
    def original_players(team: int | None = None, q: str | None = None,
                         offset: int = 0, limit: int = Query(100, le=5000)):
        players = state.catalog().players
        if team is not None:
            players = [p for p in players if team in p['teams']]
        if q:
            needle = q.lower()
            players = [p for p in players if needle in p['display_name'].lower()
                       or needle in f"{p['first_name']} {p['last_name']}".lower()]
        images = state.original_images
        return {'total': len(players),
                'items': [{**p, 'photo': images.has_photo(p['id'])} for p in players[offset:offset + limit]]}

    ORIGINAL_IMAGE_CACHE = {'Cache-Control': 'public, max-age=86400'}

    @app.get('/api/originals/crests/{teamid}.webp')
    def original_crest(teamid: int):
        """Menu crest of an original team (128 px); 404 for the game's internal teams, which have none."""
        state.catalog()  # 409 when original files are missing
        data = state.original_images.crest(teamid)
        if data is None:
            raise HTTPException(404)
        return Response(data, media_type='image/webp', headers=ORIGINAL_IMAGE_CACHE)

    @app.get('/api/originals/league-images/{leagueid}.webp')
    def original_league_image(leagueid: int):
        """Image of an original league in the selector (the square flag of its country); 404 when it has none."""
        league = next((lg for lg in state.catalog().leagues if lg['id'] == leagueid), None)
        data = state.original_images.league_flag(league['country']) if league else None
        if data is None:
            raise HTTPException(404)
        return Response(data, media_type='image/webp', headers=ORIGINAL_IMAGE_CACHE)

    @app.get('/api/originals/photos/{playerid}.webp')
    def original_photo(playerid: int):
        """Menu photo of an original player (128 px); 404 when the game has none (most generic heads)."""
        state.catalog()
        data = state.original_images.photo(playerid)
        if data is None:
            raise HTTPException(404)
        return Response(data, media_type='image/webp', headers=ORIGINAL_IMAGE_CACHE)

    @app.get('/api/originals/appearance/{field}/{code}.webp')
    def original_appearance_image(field: str, code: int, variant: int = 0):
        """The game's thumbnail of a generic appearance code (variant: color of a hair or beard style); 404 when it has none."""
        state.catalog()
        data = state.original_images.appearance(field, code, variant) if field in appearance_thumbs.FIELDS else None
        if data is None:
            raise HTTPException(404)
        return Response(data, media_type='image/webp', headers=ORIGINAL_IMAGE_CACHE)

    # ---------------------------------------------------------------- valid values
    @app.get('/api/catalog')
    def catalog():
        with state.activity.task('game_data') as phase:
            phase('database')
            return catalog_body()

    def catalog_body():
        c = state.catalog()
        return {'positions': c.positions,
                'nations': c.nations, 'appearance': c.appearance_options,
                # what the "randomize" button draws from: no green hair
                'appearance_natural': {f: c.generic_appearance_options[f] for f in ('hairtypecode', 'haircolorcode')},
                'hair_groups': c.hair_groups,
                'skills': {k: {'min': lo, 'max': hi} for k, (lo, hi) in SKILLS.items()},
                'template_teams': [t for t in c.teams if t['generic']],
                'max_roster': builder.MAX_ROSTER,
                'max_leagues': len(builder.IMAGE_COUNTRIES), 'max_league_teams': builder.MAX_LEAGUE_TEAMS,
                'hair_colors': {code: preview.hair_color(code) for code in c.appearance_options['haircolorcode']},
                'lineup_modes': c.lineup_modes,
                'street_options': c.street_options,
                'kit_fonts': c.kit_fonts,  # real kits: name fonts (with their names) and number fonts by color
                'kit_print': c.kit_print,  # real kits: each team's fonts and name layout (empty fields keep these)
                'gloves': {'slots': len(gloves.free_codes(state.game))},
                'balls': {'slots': len(balls.free_ids(state.game))},
                'stadium_filters': c.stadium_filters,
                'boots': {'street_slots': len(boots.free_street_codes(state.game)),
                          'surface_fields': boots.SURFACE_FIELDS},
                'street_arms': preview.STREET_ARMS,
                'street_full_length_bottoms': preview.STREET_FULL_LENGTH_BOTTOMS,
                'template_street': {t['id']: c.template_street(t['id']) for t in c.teams if t['generic']},
                'ranges': {'height': c.field_range('players', 'height'), 'weight': c.field_range('players', 'weight'),
                           'number': c.field_range('teamplayerlinks', 'jerseynumber')}}

    # ---------------------------------------------------------------- images
    @app.post('/api/images')
    async def upload_image(file: UploadFile = File(...)):
        """Stores an image in the project under a provisional name; saving the project gives it the fixed name of
        its entity (teams/team-<uid>, teams/kits/team-<uid>-<slot>-<part>, players/player-<uid>,
        leagues/league-<uid>[-wide]). Any image fits (bigger game entries move to the
        end of the archive)."""
        data = await file.read()
        try:
            Image.open(io.BytesIO(data)).verify()
            path = state.store.save_image(file.filename, data)
        except Exception:
            raise HTTPException(400, {'code': 'invalid_image', 'message': 'Arquivo de imagem inválido.'})
        return {'path': path}

    def project_image(path):
        try:
            full = state.store.image_path(path)
        except ValueError:
            raise HTTPException(400, 'invalid image path')
        if not os.path.isfile(full):
            raise HTTPException(404)
        return full

    @app.get('/api/preview/photo.png')
    def photo_preview(path: str):
        """Player photo as the game shows it (square crop, photo.SIZE px, DXT5)."""
        im = photo.preview(Image.open(project_image(path)))
        buf = io.BytesIO()
        im.save(buf, format='PNG')
        return Response(buf.getvalue(), media_type='image/png', headers=NO_CACHE)

    @app.get('/api/images/{name:path}')
    def get_image(name: str):
        try:
            path = state.store.image_path(f'images/{name}')
        except ValueError:
            raise HTTPException(400, 'invalid image path')
        if not os.path.isfile(path):
            raise HTTPException(404)
        return FileResponse(path, headers=NO_CACHE)

    # ---------------------------------------------------------------- boots
    BOOT_ERROR_TEXT = {
        'boot_file_too_big': 'Arquivo grande demais para uma chuteira.',
        'boot_mesh_not_pc': 'A malha não é de um pack de PC (FIFA 14–16): envie o shoe_<id>.rx3 do pack.',
        'boot_mesh_invalid': 'Arquivo de malha inválido: envie o shoe_<id>.rx3 do pack.',
        'boot_mesh_not_boot': 'Esse arquivo não parece a malha de uma chuteira (sem os ossos do pé).',
        'boot_texture_not_pc': 'A textura não é de um pack de PC (FIFA 14–16): envie o shoe_<id>_0_textures.rx3.',
        'boot_texture_invalid': 'Arquivo de textura inválido: envie o shoe_<id>_0_textures.rx3 do pack.',
        'boot_thumbnail_invalid': 'Miniatura inválida (use PNG, JPG ou WebP).',
        'boot_thumbnail_too_big': 'Miniatura grande demais (máximo 5 MB).',
        'boot_zip_file_missing': 'O arquivo citado no manifest não está no zip.',
    }
    BOOT_ZIP_ERROR_TEXT = {
        'not_a_zip': 'O arquivo não é um zip.',
        'zip_not_flat': 'O zip só pode ter o manifest.json e os arquivos soltos (sem pastas).',
        'no_manifest': 'O zip não tem o manifest.json.',
        'zip_too_big': 'O zip é grande demais.',
        'invalid_manifest': 'O manifest.json não está no formato de chuteiras do app.',
        'zip_too_new': 'Esse zip foi feito por uma versão mais nova do app: atualize o app para importar.',
    }

    def boot_failure(e):
        return HTTPException(400, {'code': e.code, 'message': BOOT_ERROR_TEXT.get(e.code, e.code)})

    def boot_file(path):
        try:
            full = state.store.boot_file_path(path)
        except ValueError:
            raise HTTPException(400, 'invalid boot file path')
        if not os.path.isfile(full):
            raise HTTPException(404)
        with open(full, 'rb') as f:
            return f.read()

    def game_boot_code(code):
        if code not in boots.game_codes(state.game):
            raise HTTPException(404, {'code': 'original_boot_not_found', 'message': f'Chuteira {code} não existe.'})

    @app.get('/api/originals/boots')
    def original_boots():
        """The game's own boots: code, whether it may go on the street, how many of the game's players wear it."""
        return state.catalog().game_boots

    @app.get('/api/originals/boots/{code}.webp')
    def original_boot_thumbnail(code: int):
        state.catalog()
        game_boot_code(code)
        return Response(state.boots.game_thumbnail(code), media_type='image/webp', headers=ORIGINAL_IMAGE_CACHE)

    @app.post('/api/originals/boots/{code}/edit')
    def edit_original_boot(code: int, uid: str = Query(pattern=UID_PATTERN)):
        """Starts editing one of the game's boots: the entry comes back with the app's name and credits for it and
        no files of its own (the game's stay until the user sends new ones)."""
        state.catalog()
        game_boot_code(code)
        return boots.original_entry(code, uid).model_dump(mode='json', exclude_none=True)

    @app.post('/api/boots/files')
    async def upload_boot_file(kind: str = Query(pattern='^(mesh|texture)$'), file: UploadFile = File(...)):
        """Stores a pack file of a boot (checked) under a provisional name; saving the project gives it the boot's."""
        data = await file.read()
        try:
            state.boots.check(kind, data)
        except boots.BootError as e:
            raise boot_failure(e)
        return {'path': state.store.save_boot_file(file.filename, data)}

    @app.post('/api/boots/thumbnail')
    async def upload_boot_thumbnail(file: UploadFile = File(...)):
        data = await file.read()
        try:
            state.boots.check_thumbnail(file.filename, data)
        except boots.BootError as e:
            raise boot_failure(e)
        return {'path': state.store.save_image(file.filename, data)}

    @app.get('/api/boots/thumb.webp')
    def boot_thumbnail(mesh: str | None = None, texture: str | None = None, image: str | None = None):
        """Small picture of a project boot for the lists: its thumbnail, or the boot drawn from its files."""
        try:
            if image:
                with open(project_image(image), 'rb') as f:
                    data = state.boots.thumbnail(image=f.read())
            elif mesh and texture:
                data = state.boots.thumbnail(boot_file(mesh), boot_file(texture))
            else:
                raise HTTPException(404)
        except boots.BootError as e:
            raise boot_failure(e)
        return Response(data, media_type='image/webp', headers=NO_CACHE)

    @app.get('/api/preview/boot.glb')
    def boot_glb(mesh: str, texture: str):
        """The user's boot converted as the game will wear it (node 'shoes')."""
        try:
            return Response(state.boots.glb(boot_file(mesh), boot_file(texture)), media_type='model/gltf-binary',
                            headers=NO_CACHE)
        except boots.BootError as e:
            raise boot_failure(e)

    @app.get('/api/preview/boot.png')
    def boot_png(mesh: str, texture: str):
        try:
            return Response(state.boots.color_png(boot_file(mesh), boot_file(texture)), media_type='image/png',
                            headers=NO_CACHE)
        except boots.BootError as e:
            raise boot_failure(e)

    @app.post('/api/boots/import')
    def import_boots(file: UploadFile = File(...)):
        """Boots of a shared zip (boot_service): each with a new uid and its files as provisional uploads. Nothing
        is saved: one boot fills the form, many are added by the client (and saved)."""
        try:
            kind, items, problems = state.boots.read_zip(file.file, state.store.save_boot_file, state.store.save_image)
        except BootZipError as e:
            raise HTTPException(400, {'code': 'invalid_boot_zip', 'reason': e.code,
                                      'message': BOOT_ZIP_ERROR_TEXT.get(e.code, e.code)})
        return {'kind': kind, 'boots': items,
                'problems': [{**p, 'message': BOOT_ERROR_TEXT.get(p['code'], p['code'])} for p in problems]}

    class BootExport(BaseModel):
        uids: list[str] = Field(min_length=1)
        many: bool = False  # the many-boots format even for one

    @app.post('/api/boots/export')
    def export_boots(req: BootExport):
        """Zip of saved boots (new ones, and edited game boots with files of their own) to share."""
        project = load_project()
        by_uid = {b.uid: b for b in project.boots}
        picked = [by_uid[u] for u in req.uids if u in by_uid and (not by_uid[u].is_original or by_uid[u].has_files)]
        if len(picked) != len(req.uids):
            raise HTTPException(400, {'code': 'boot_not_exportable',
                                      'message': 'Salve antes de baixar (e as originais só se tiverem arquivos novos).'})
        many = req.many or len(picked) > 1
        buf = io.BytesIO()
        state.boots.write_zip(picked, state.store.folder, buf, many)
        slug = file_slug(picked[0].name).encode('ascii', 'ignore').decode() or picked[0].uid
        name = 'boots.zip' if many else f'boot-{slug}.zip'
        return Response(buf.getvalue(), media_type='application/zip',
                        headers={'Content-Disposition': f'attachment; filename="{name}"'})

    # ---------------------------------------------------------------- leagues, teams and players shared in a zip
    SHARE_PROBLEM_TEXT = {
        'zip_file_missing': 'O arquivo citado no manifest não está no zip.',
        'zip_file_too_big': 'Arquivo grande demais.',
        'image_invalid': 'Imagem inválida (use PNG, JPG ou WebP).',
        'invalid_item': 'Item fora do formato do app: ficou de fora.',
        'face_files_missing': 'Faltam arquivos da face real: o jogador entra com a cabeça genérica.',
    }
    SHARE_ZIP_ERROR_TEXT = {
        'not_a_zip': 'O arquivo não é um zip.',
        'zip_not_flat': 'O zip só pode ter o manifest.json e os arquivos soltos (sem pastas).',
        'no_manifest': 'O zip não tem o manifest.json.',
        'zip_too_big': 'O zip é grande demais.',
        'invalid_manifest': 'O manifest.json não está no formato do app.',
        'wrong_kind': 'Esse zip é de outro tipo (ligas, times ou jogadores): importe na tela certa.',
        'zip_too_new': 'Esse zip foi feito por uma versão mais nova do app: atualize o app para importar.',
        'import_expired': 'A importação expirou: envie o zip de novo.',
        'invalid_target_uid': 'Identificador de destino inválido.',
        'use_package_import': 'Esse arquivo é um pacote de patch (.fifapkg.zip): use "Importar pacote".',
        'not_a_package': 'O arquivo não é um pacote de patch (.fifapkg.zip).',
        'invalid_package': 'O pacote não está no formato esperado.',
        'package_too_new': 'Esse pacote foi feito por uma versão mais nova do extrator: atualize o app para importar.',
        'invalid_prefix': 'Prefixo inválido: use só letras, números, - e _.',
    }
    SHARE_KIND = Path(pattern='^(leagues|teams|players)$')

    def share_failure(e):
        return HTTPException(400, {'code': 'invalid_share_zip', 'reason': e.code,
                                   'message': SHARE_ZIP_ERROR_TEXT.get(e.code, e.code)})

    @app.post('/api/share/package/inspect')
    def share_package_inspect(file: UploadFile = File(...), prefix: str = Form(fifapackage.DEFAULT_PREFIX)):
        """A FIFA patch package (fsmod.fifapackage) converted for this game: one share zip per kind, each with its
        token for /api/share/{kind}/apply (leagues, then teams, then players). Nothing changes in the project."""
        try:
            result = state.shares.inspect_package(file.file, prefix)
        except ShareZipError as e:
            raise share_failure(e)
        for part in result['kinds'].values():
            part['problems'] = [{**p, 'message': SHARE_PROBLEM_TEXT.get(p['code'], p['code'])} for p in part['problems']]
        return result

    @app.post('/api/share/{kind}/inspect')
    def share_inspect(kind: str = SHARE_KIND, file: UploadFile = File(...)):
        """What a shared zip of leagues, teams or players holds (share_service): nothing changes in the project; the
        client compares it with the draft (entries it replaces, links not found) and then calls apply."""
        try:
            result = state.shares.inspect(kind, file.file)
        except ShareZipError as e:
            raise share_failure(e)
        result['problems'] = [{**p, 'message': SHARE_PROBLEM_TEXT.get(p['code'], p['code'])} for p in result['problems']]
        return result

    class ShareApply(BaseModel):
        token: str
        uids: list[str] = Field(min_length=1)
        as_uids: dict[str, str] = {}  # uid in the zip -> uid it takes (a zip uploaded on an entry's page fills it)

    @app.post('/api/share/{kind}/apply')
    def share_apply(req: ShareApply, kind: str = SHARE_KIND):
        """The chosen entries of an inspected zip with their files put into the project (images as uploads, real
        faces in faces/<uid>/): the client merges them into the draft and saves."""
        try:
            items = state.shares.apply(kind, req.token, req.uids, state.store.folder, state.store.save_image,
                                       req.as_uids, save_font=state.store.save_font_file)
        except ShareZipError as e:
            raise share_failure(e)
        return {'items': items}

    class ShareExport(BaseModel):
        uids: list[str] = Field(min_length=1)
        many: bool = False  # the several-entries layout even for one

    @app.post('/api/share/{kind}/export')
    def share_export(req: ShareExport, kind: str = SHARE_KIND):
        """Zip of saved leagues, teams or players to share."""
        by_uid = {e.uid: e for e in getattr(load_project(), kind)}
        picked = [by_uid[u] for u in req.uids if u in by_uid]
        if len(picked) != len(req.uids):
            raise HTTPException(400, {'code': 'share_not_saved', 'message': 'Salve o projeto antes de baixar.'})
        buf = io.BytesIO()
        state.shares.write_zip(kind, picked, state.store.folder, buf, req.many)
        if len(picked) == 1 and not req.many:
            entry = picked[0]
            label = entry.shown_name if kind == 'players' else entry.name
            slug = file_slug(label).encode('ascii', 'ignore').decode() or entry.uid
            name = f'{kind[:-1]}-{slug}.zip'
        else:
            name = f'{kind}.zip'
        return Response(buf.getvalue(), media_type='application/zip',
                        headers={'Content-Disposition': f'attachment; filename="{name}"'})

    # ---------------------------------------------------------------- balls
    BALL_ERROR_TEXT = {
        'ball_file_too_big': 'Arquivo grande demais para uma bola.',
        'ball_mesh_not_pc': 'A malha não é de um pack de PC (FIFA 16): envie o ball_<id>.rx3 do pack.',
        'ball_mesh_invalid': 'Arquivo de malha inválido: envie o ball_<id>.rx3 do pack.',
        'ball_mesh_not_ball': 'Esse arquivo não parece a malha de uma bola (tamanho diferente).',
        'ball_mesh_layout': 'A malha dessa bola tem um formato que o app não sabe converter.',
        'ball_texture_not_pc': 'A textura não é de um pack de PC (FIFA 16): envie o ball_<id>_textures.rx3.',
        'ball_texture_invalid': 'Arquivo de textura inválido: envie o ball_<id>_textures.rx3 do pack.',
        'ball_thumbnail_invalid': 'Miniatura inválida (use PNG, JPG ou WebP).',
        'ball_thumbnail_too_big': 'Miniatura grande demais (máximo 5 MB).',
        'ball_zip_file_missing': 'O arquivo citado no manifest não está no zip.',
    }
    BALL_ZIP_ERROR_TEXT = {
        'not_a_zip': 'O arquivo não é um zip.',
        'zip_not_flat': 'O zip só pode ter o manifest.json e os arquivos soltos (sem pastas).',
        'no_manifest': 'O zip não tem o manifest.json.',
        'zip_too_big': 'O zip é grande demais.',
        'invalid_manifest': 'O manifest.json não está no formato de bolas do app.',
        'zip_too_new': 'Esse zip foi feito por uma versão mais nova do app: atualize o app para importar.',
    }

    def ball_failure(e):
        return HTTPException(400, {'code': e.code, 'message': BALL_ERROR_TEXT.get(e.code, e.code)})

    def ball_file(path):
        try:
            full = state.store.ball_file_path(path)
        except ValueError:
            raise HTTPException(400, 'invalid ball file path')
        if not os.path.isfile(full):
            raise HTTPException(404)
        with open(full, 'rb') as f:
            return f.read()

    def game_ball_id(ball_id):
        if ball_id not in balls.game_ids(state.game):
            raise HTTPException(404, {'code': 'original_ball_not_found', 'message': f'Bola {ball_id} não existe.'})

    @app.get('/api/originals/balls')
    def original_balls():
        """The game's own balls: id, the game's name for it and how many stadium rows use it."""
        return state.catalog().game_balls

    @app.get('/api/originals/balls/{ball_id}.webp')
    def original_ball_thumbnail(ball_id: int):
        state.catalog()
        game_ball_id(ball_id)
        return Response(state.balls.game_thumbnail(ball_id), media_type='image/webp', headers=ORIGINAL_IMAGE_CACHE)

    @app.post('/api/originals/balls/{ball_id}/edit')
    def edit_original_ball(ball_id: int, uid: str = Query(pattern=UID_PATTERN)):
        """Starts editing one of the game's balls: the entry comes back with the app's name and credits for it and
        no files of its own (the game's stay until the user sends new ones)."""
        state.catalog()
        game_ball_id(ball_id)
        return balls.original_entry(ball_id, uid).model_dump(mode='json', exclude_none=True)

    @app.post('/api/balls/files')
    async def upload_ball_file(kind: str = Query(pattern='^(mesh|texture)$'), file: UploadFile = File(...)):
        """Stores a pack file of a ball (checked) under a provisional name; saving the project gives it the ball's."""
        data = await file.read()
        try:
            state.balls.check(kind, data)
        except balls.BallError as e:
            raise ball_failure(e)
        return {'path': state.store.save_ball_file(file.filename, data)}

    @app.post('/api/balls/thumbnail')
    async def upload_ball_thumbnail(file: UploadFile = File(...)):
        data = await file.read()
        try:
            state.balls.check_thumbnail(file.filename, data)
        except balls.BallError as e:
            raise ball_failure(e)
        return {'path': state.store.save_image(file.filename, data)}

    @app.get('/api/balls/thumb.webp')
    def ball_thumbnail(mesh: str | None = None, texture: str | None = None, image: str | None = None):
        """Small picture of a project ball for the lists: its thumbnail, or the ball drawn from its files."""
        try:
            if image:
                with open(project_image(image), 'rb') as f:
                    data = state.balls.thumbnail(image=f.read())
            elif mesh and texture:
                data = state.balls.thumbnail(ball_file(mesh), ball_file(texture))
            else:
                raise HTTPException(404)
        except balls.BallError as e:
            raise ball_failure(e)
        return Response(data, media_type='image/webp', headers=NO_CACHE)

    @app.get('/api/preview/ball.glb')
    def ball_glb(mesh: str, texture: str):
        """The user's ball converted as the game will show it (node 'ball')."""
        try:
            return Response(state.balls.glb(ball_file(mesh), ball_file(texture)), media_type='model/gltf-binary',
                            headers=NO_CACHE)
        except balls.BallError as e:
            raise ball_failure(e)

    @app.get('/api/preview/ball.png')
    def ball_png(mesh: str, texture: str):
        try:
            return Response(state.balls.color_png(ball_file(mesh), ball_file(texture)), media_type='image/png',
                            headers=NO_CACHE)
        except balls.BallError as e:
            raise ball_failure(e)

    @app.get('/api/preview/ball/{ball_id}.glb')
    def game_ball_glb(ball_id: int):
        game_ball_id(ball_id)
        return Response(state.balls.game_glb(ball_id), media_type='model/gltf-binary', headers=PREVIEW_CACHE)

    @app.get('/api/preview/ball/{ball_id}.png')
    def game_ball_png(ball_id: int):
        game_ball_id(ball_id)
        return Response(state.balls.game_png(ball_id), media_type='image/png', headers=PREVIEW_CACHE)

    @app.post('/api/balls/import')
    def import_balls(file: UploadFile = File(...)):
        """Balls of a shared zip (ball_service): each with a new uid and its files as provisional uploads. Nothing
        is saved: one ball fills the form, many are added by the client (and saved)."""
        try:
            kind, items, problems = state.balls.read_zip(file.file, state.store.save_ball_file, state.store.save_image)
        except BallZipError as e:
            raise HTTPException(400, {'code': 'invalid_ball_zip', 'reason': e.code,
                                      'message': BALL_ZIP_ERROR_TEXT.get(e.code, e.code)})
        return {'kind': kind, 'balls': items,
                'problems': [{**p, 'message': BALL_ERROR_TEXT.get(p['code'], p['code'])} for p in problems]}

    class BallExport(BaseModel):
        uids: list[str] = Field(min_length=1)
        many: bool = False  # the many-balls format even for one

    @app.post('/api/balls/export')
    def export_balls(req: BallExport):
        """Zip of saved balls (new ones, and edited game balls with files of their own) to share."""
        project = load_project()
        by_uid = {b.uid: b for b in project.balls}
        picked = [by_uid[u] for u in req.uids if u in by_uid and (not by_uid[u].is_original or by_uid[u].has_files)]
        if len(picked) != len(req.uids):
            raise HTTPException(400, {'code': 'ball_not_exportable',
                                      'message': 'Salve antes de baixar (e as originais só se tiverem arquivos novos).'})
        many = req.many or len(picked) > 1
        buf = io.BytesIO()
        state.balls.write_zip(picked, state.store.folder, buf, many)
        slug = file_slug(picked[0].name).encode('ascii', 'ignore').decode() or picked[0].uid
        name = 'balls.zip' if many else f'ball-{slug}.zip'
        return Response(buf.getvalue(), media_type='application/zip',
                        headers={'Content-Disposition': f'attachment; filename="{name}"'})

    # ---------------------------------------------------------------- gloves
    GLOVE_ERROR_TEXT = {
        'glove_file_too_big': 'Arquivo grande demais para uma luva.',
        'glove_texture_not_pc': 'O arquivo não é de um pack de PC (FIFA 16): envie o gkglove_<id>_textures.rx3 do pack.',
        'glove_texture_invalid': 'Arquivo de luva inválido: envie o gkglove_<id>_textures.rx3 do pack.',
        'glove_thumbnail_invalid': 'Miniatura inválida (use PNG, JPG ou WebP).',
        'glove_thumbnail_too_big': 'Miniatura grande demais (máximo 5 MB).',
        'glove_zip_file_missing': 'O arquivo citado no manifest não está no zip.',
    }
    GLOVE_ZIP_ERROR_TEXT = {
        'not_a_zip': 'O arquivo não é um zip.',
        'zip_not_flat': 'O zip só pode ter o manifest.json e os arquivos soltos (sem pastas).',
        'no_manifest': 'O zip não tem o manifest.json.',
        'zip_too_big': 'O zip é grande demais.',
        'invalid_manifest': 'O manifest.json não está no formato de luvas do app.',
        'zip_too_new': 'Esse zip foi feito por uma versão mais nova do app: atualize o app para importar.',
    }

    def glove_failure(e):
        return HTTPException(400, {'code': e.code, 'message': GLOVE_ERROR_TEXT.get(e.code, e.code)})

    def glove_file(path):
        try:
            full = state.store.glove_file_path(path)
        except ValueError:
            raise HTTPException(400, 'invalid glove file path')
        if not os.path.isfile(full):
            raise HTTPException(404)
        with open(full, 'rb') as f:
            return f.read()

    def game_glove_code(code):
        if code not in gloves.game_codes(state.game):
            raise HTTPException(404, {'code': 'original_glove_not_found', 'message': f'Luva {code} não existe.'})

    @app.get('/api/originals/gloves')
    def original_gloves():
        """The game's own gloves: code and how many of the game's players have it."""
        return state.catalog().game_gloves

    @app.get('/api/originals/gloves/{code}.webp')
    def original_glove_thumbnail(code: int):
        state.catalog()
        game_glove_code(code)
        return Response(state.gloves.game_thumbnail(code), media_type='image/webp', headers=ORIGINAL_IMAGE_CACHE)

    @app.post('/api/originals/gloves/{code}/edit')
    def edit_original_glove(code: int, uid: str = Query(pattern=UID_PATTERN)):
        """Starts editing one of the game's gloves: the entry comes back with the app's name and credits for it and
        no file of its own (the game's stay until the user sends a new one)."""
        state.catalog()
        game_glove_code(code)
        return gloves.original_entry(code, uid).model_dump(mode='json', exclude_none=True)

    @app.post('/api/gloves/files')
    async def upload_glove_file(file: UploadFile = File(...)):
        """Stores a glove's pack file (checked) under a provisional name; saving the project gives it the glove's."""
        data = await file.read()
        try:
            state.gloves.check(data)
        except gloves.GloveError as e:
            raise glove_failure(e)
        return {'path': state.store.save_glove_file(file.filename, data)}

    @app.post('/api/gloves/thumbnail')
    async def upload_glove_thumbnail(file: UploadFile = File(...)):
        data = await file.read()
        try:
            state.gloves.check_thumbnail(file.filename, data)
        except gloves.GloveError as e:
            raise glove_failure(e)
        return {'path': state.store.save_image(file.filename, data)}

    @app.get('/api/gloves/thumb.webp')
    def glove_thumbnail(texture: str | None = None, image: str | None = None):
        """Small picture of a project glove for the lists: its thumbnail, or the glove drawn from its file."""
        try:
            if image:
                with open(project_image(image), 'rb') as f:
                    data = state.gloves.thumbnail(image=f.read())
            elif texture:
                data = state.gloves.thumbnail(texture=glove_file(texture))
            else:
                raise HTTPException(404)
        except gloves.GloveError as e:
            raise glove_failure(e)
        return Response(data, media_type='image/webp', headers=NO_CACHE)

    @app.get('/api/preview/glove.png')
    def glove_png(texture: str):
        """Color map of the user's glove as the game will show it (the 3D preview's texture)."""
        try:
            return Response(state.gloves.color_png(glove_file(texture)), media_type='image/png', headers=NO_CACHE)
        except gloves.GloveError as e:
            raise glove_failure(e)

    @app.post('/api/gloves/import')
    def import_gloves(file: UploadFile = File(...)):
        """Gloves of a shared zip (glove_service): each with a new uid and its files as provisional uploads. Nothing
        is saved: one glove fills the form, many are added by the client (and saved)."""
        try:
            kind, items, problems = state.gloves.read_zip(file.file, state.store.save_glove_file,
                                                          state.store.save_image)
        except GloveZipError as e:
            raise HTTPException(400, {'code': 'invalid_glove_zip', 'reason': e.code,
                                      'message': GLOVE_ZIP_ERROR_TEXT.get(e.code, e.code)})
        return {'kind': kind, 'gloves': items,
                'problems': [{**p, 'message': GLOVE_ERROR_TEXT.get(p['code'], p['code'])} for p in problems]}

    class GloveExport(BaseModel):
        uids: list[str] = Field(min_length=1)
        many: bool = False  # the many-gloves format even for one

    @app.post('/api/gloves/export')
    def export_gloves(req: GloveExport):
        """Zip of saved gloves (new ones, and edited game gloves with a file of their own) to share."""
        project = load_project()
        by_uid = {g.uid: g for g in project.gloves}
        picked = [by_uid[u] for u in req.uids if u in by_uid and (not by_uid[u].is_original or by_uid[u].has_files)]
        if len(picked) != len(req.uids):
            raise HTTPException(400, {'code': 'glove_not_exportable',
                                      'message': 'Salve antes de baixar (e as originais só se tiverem arquivo novo).'})
        many = req.many or len(picked) > 1
        buf = io.BytesIO()
        state.gloves.write_zip(picked, state.store.folder, buf, many)
        slug = file_slug(picked[0].name).encode('ascii', 'ignore').decode() or picked[0].uid
        name = 'gloves.zip' if many else f'glove-{slug}.zip'
        return Response(buf.getvalue(), media_type='application/zip',
                        headers={'Content-Disposition': f'attachment; filename="{name}"'})

    @app.get('/api/preview/kit.png')
    def kit_preview(jersey: str = Query(..., pattern=r'^\d{1,3},\d{1,3},\d{1,3}$'), crest: str | None = None):
        """Kit-screen thumbnail for a jersey color (r,g,b) and an optional project crest image."""
        rgb = tuple(int(v) for v in jersey.split(','))
        if any(v > 255 for v in rgb):
            raise HTTPException(400, 'invalid color')
        crest_img = Image.new('RGBA', (26, 26), (0, 0, 0, 0))
        if crest:
            try:
                path = state.store.image_path(crest)
            except ValueError:
                raise HTTPException(400, 'invalid image path')
            if os.path.isfile(path):
                crest_img = Image.open(path).convert('RGBA')
        state.catalog()
        im, _ = kit.thumbnail(state.game, rgb, crest_img)
        buf = io.BytesIO()
        im.save(buf, format='PNG')
        return Response(buf.getvalue(), media_type='image/png')

    # ---------------------------------------------------------------- real faces (FIFA 14 packs)
    class FacePick(BaseModel):
        folder: str
        face_id: int
        player: str

    def faces_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except FaceError as e:
            raise HTTPException(e.status, {'code': e.code, 'message': e.message, **({'error': e.error} if e.error else {})})

    def png_response(data, cache=True):
        return Response(data, media_type='image/png', headers=PREVIEW_CACHE if cache else None)

    UI_FONT_ERROR_TEXT = {
        'ui_font_not_truetype': 'A fonte precisa ser TrueType (.ttf com contornos TrueType); fontes OpenType/CFF '
                                'não servem.',
        'ui_font_unreadable': 'O arquivo não é uma fonte TrueType válida.',
    }

    def ui_font_failure(e):
        return HTTPException(400, {'code': e.code, 'message': UI_FONT_ERROR_TEXT.get(e.code, e.code)})

    @app.post('/api/ui-fonts/files')
    async def upload_ui_font(file: UploadFile = File(...)):
        """Stores a menu font (checked) under fonts/ with a provisional name; saving the project gives it its slot's
        name. {'path', 'name': the file's own font name, 'missing_chars': characters of the game's texts it lacks}."""
        data = await file.read()
        try:
            uifonts.check(data)
        except uifonts.UiFontError as e:
            raise ui_font_failure(e)
        return {'path': state.store.save_font_file('font.ttf', data), 'name': uifonts.font_name(data),
                'missing_chars': uifonts.missing_chars(data)}

    @app.get('/api/ui-fonts/{slot}/preview.png')
    def ui_font_preview(slot: model.UiFontSlot, file: str | None = None):
        """Sample text in a menu font: the project file `file` converted as the patch does, else the game's font."""
        data = None
        if file:
            try:
                with open(state.store.font_file_path(file), 'rb') as f:
                    data = f.read()
            except (OSError, ValueError):
                raise HTTPException(404, 'font file not found')
        try:
            return png_response(uifonts.preview(state.game, slot, data), cache=False)
        except uifonts.UiFontError as e:
            raise ui_font_failure(e)

    @app.post('/api/facepack/browse')
    def facepack_browse():
        """Opens the Windows folder picker on the user's machine; {'folder': path or None (cancelled)}."""
        dirs = state.config.face_pack_dirs
        return {'folder': browse_folder(dirs[-1] if dirs else None, 'Pasta do pack de faces (FIFA 14)')}

    @app.get('/api/facepack/packs')
    def facepack_packs(folder: list[str] | None = Query(None)):
        """The face pack folders of the settings, or the `folder`s given (to check them before saving the settings):
        [{folder, name, count, warnings, error}] (error = facepack_not_found for a folder without faces; warnings =
        problems of its manifest.json, fsmod.facepack.read_manifest)."""
        return {'packs': state.faces.packs(folder if folder is not None else state.config.face_pack_dirs)}

    @app.get('/api/facepack')
    def facepack_page(offset: int = Query(0, ge=0), limit: int = Query(60, ge=1, le=500), q: str = '',
                      pack: str | None = None, folder: str | None = None):
        """One page of the faces of all the face pack folders of the settings, in their order, then by id:
        {total (matching q and pack), items, packs}. Each item: {id, hair, hairlod, photo, folder, pack (name) and,
        when the pack's manifest.json lists it, name, credits, credits_url}. q looks in the id, name, credits and pack
        name; pack = folder of one pack only. folder = a folder picked on the player screen for that visit only (only
        its faces, the settings are not used nor changed)."""
        if folder:
            faces_call(state.faces.parts, folder)  # facepack_not_found for a folder without faces
            return state.faces.page([folder], offset, limit, q)
        if not state.config.face_pack_dirs:
            raise HTTPException(404, {'code': 'facepack_not_set',
                                      'message': 'Indique a pasta do pack de faces nas Configurações.'})
        return state.faces.page(state.config.face_pack_dirs, offset, limit, q, pack)

    @app.get('/api/facepack/thumb.png')
    def facepack_thumb(face: int, folder: str | None = None, player: str | None = None):
        """Face seen from the front (gallery), from a pack (folder) or from the project (player uid)."""
        if not (folder or player):
            raise HTTPException(404)
        key, files = faces_call(state.faces.source_files, folder, face, state.store.folder, player)
        return png_response(faces_call(state.faces.thumbnail, key, files))

    @app.post('/api/facepack/use')
    def facepack_use(pick: FacePick):
        """Copies the face's files into the project (faces/<player uid>/); the client then sets player.face, which
        keeps what the pack's manifest.json says about the face (name, credits, credits_url)."""
        faces_call(state.faces.copy_to_project, pick.folder, pick.face_id, state.store.folder, pick.player)
        pack, info = faces_call(state.faces.face_info, pick.folder, pick.face_id)
        # the app's current options for new faces (scalp paint off: it helps few faces and stains others; hair
        # 'volume'); a face saved without them still means the old ones (ScannedFace.paint_scalp / hair_mode)
        return {'face': {'source_id': pick.face_id, 'pack': pack, **scanface.NEW_FACE_OPTIONS, **info}}

    @app.get('/api/facepack/hair-color')
    def facepack_hair_color(face: int, folder: str | None = None, player: str | None = None):
        """{'haircolorcode': the game hair color closest to the face's own hair, or None (no hair)}: suggested for
        the player when a real face is looked at (the scalp paint uses the player's hair color)."""
        if not (folder or player):
            raise HTTPException(404)
        codes = state.catalog().generic_appearance_options['haircolorcode']
        _, files = faces_call(state.faces.source_files, folder, face, state.store.folder, player)
        try:
            rgb = scanface.hair_rgb(files)
        except (ValueError, LookupError, ArithmeticError, TypeError, struct.error):
            rgb = None  # unreadable hair: no suggestion
        return {'haircolorcode': preview.nearest_hair_color(rgb, codes) if rgb else None}

    class FaceCopy(BaseModel):
        from_player: str = Field(pattern=UID_PATTERN)
        to_player: str = Field(pattern=UID_PATTERN)
        face_id: int

    @app.post('/api/faces/copy')
    def faces_copy(copy: FaceCopy):
        """Copies a player's real face files to another player of the project (the "Copy" of a player)."""
        folder = state.store.folder
        files = scanface.read_files(scanface.project_face_dir(folder, copy.from_player), copy.face_id)
        if not files:
            raise HTTPException(404, {'code': 'face_not_found', 'message': 'Face do jogador original não encontrada.'})
        scanface.write_files(scanface.project_face_dir(folder, copy.to_player), copy.face_id, files)
        return {'ok': True}

    SCANNED_ASSETS = {'head.glb', 'hair.glb', 'hairlod.glb', 'face.png', 'eyes.png', 'hair.png', 'cap.png', 'strands.png'}

    @app.get('/api/preview/scanned/{asset}')
    def scanned_preview(asset: str, face: int, haircolor: int = 0, paint: bool = True, folder: str | None = None,
                        player: str | None = None, hair: str = 'standard',
                        thick: float = Query(scanface.HAIR_THICKNESS, ge=0, le=scanface.HAIR_THICKNESS_MAX)):
        """Converted real face (what the build writes), from a pack (folder) or from the project (player uid);
        hair = hair converter (scanface.HAIR_MODES), thick = its strand thickness."""
        if asset not in SCANNED_ASSETS or not (folder or player) or hair not in scanface.HAIR_MODES:
            raise HTTPException(404)
        state.catalog()  # 409 when original files are missing (the template lives there)
        key, files = faces_call(state.faces.source_files, folder, face, state.store.folder, player)
        return scanned_asset(asset, faces_call(state.faces.converted, key, files, haircolor, paint, hair, thick))

    @app.get('/api/preview/scanned-check')
    def scanned_preview_check(face: int, haircolor: int = 0, paint: bool = True, folder: str | None = None,
                              player: str | None = None, hair: str = 'standard',
                              thick: float = Query(scanface.HAIR_THICKNESS, ge=0, le=scanface.HAIR_THICKNESS_MAX)):
        """Whether the face converts (same query as /api/preview/scanned): 422 face_unsupported when it does not, so the
        client shows that instead of a 3D preview that would never load."""
        if not (folder or player) or hair not in scanface.HAIR_MODES:
            raise HTTPException(404)
        state.catalog()
        key, files = faces_call(state.faces.source_files, folder, face, state.store.folder, player)
        faces_call(state.faces.converted, key, files, haircolor, paint, hair, thick)
        return {'ok': True}

    @app.get('/api/preview/game-head/{playerid}/{asset}')
    def game_head_preview(playerid: int, asset: str):
        """One of the game's own scanned heads as it is (an original player who keeps it), same assets as
        /api/preview/scanned."""
        if asset not in SCANNED_ASSETS:
            raise HTTPException(404)
        state.catalog()
        c = scanface.game_files(state.game, playerid)
        if 'head' not in c or 'face' not in c:
            raise HTTPException(404, {'code': 'face_not_found', 'message': f'O jogador {playerid} não tem cabeça escaneada.'})
        return scanned_asset(asset, c)

    def scanned_asset(asset, c):
        """Response of one asset of a scanned head ({kind: RX3b bytes} in FIFA Street format)."""
        hair_parts = {'hair.glb': 'hair', 'hairlod.glb': 'hairlod'}
        if asset == 'head.glb':
            return Response(preview.head_glb_of(c['head']), media_type='model/gltf-binary', headers=PREVIEW_CACHE)
        if asset in hair_parts:  # no hair in the pack: empty model (the viewer then draws nothing)
            glb = preview.hair_glb_of(c[hair_parts[asset]]) if hair_parts[asset] in c else preview.gltf.write_glb([])
            return Response(glb, media_type='model/gltf-binary', headers=PREVIEW_CACHE)
        if asset in ('face.png', 'eyes.png'):
            return png_response(preview.texture_png(c[asset[:-4]]))
        if 'hair_textures' not in c:
            buf = io.BytesIO()
            Image.new('L', (1, 1), 0).save(buf, format='PNG')
            return png_response(buf.getvalue())
        if asset == 'hair.png':
            return png_response(preview.hair_color_png_of(c['hair_textures']))
        return png_response(preview.hair_alpha_png_of(c['hair_textures'], asset[:-4]))

    @app.get('/api/preview/lodhead.glb')
    def lod_head_preview():
        """Head every player has at the normal play camera (drawn with the player's face texture)."""
        return Response(preview_asset(preview.lod_head_glb), media_type='model/gltf-binary', headers=PREVIEW_CACHE)

    # ---------------------------------------------------------------- 3D preview (generic heads)
    PREVIEW_CACHE = {'Cache-Control': 'public, max-age=86400'}

    def preview_asset(fn, *args):
        state.catalog()  # 409 when original files are missing
        try:
            return fn(state.game, *args)
        except KeyError:
            raise HTTPException(404, {'code': 'preview_asset_missing', 'message': 'Arquivo do jogo não encontrado.'})

    @app.get('/api/preview/head/{headtypecode}.glb')
    def head_preview(headtypecode: int):
        """Generic head mesh (nodes 'head' and 'eyes'), meters."""
        return Response(preview_asset(preview.head_glb, headtypecode), media_type='model/gltf-binary',
                        headers=PREVIEW_CACHE)

    @app.get('/api/preview/hair/{hairtypecode}.glb')
    def hair_preview(hairtypecode: int):
        """Hair mesh (nodes 'cap' and/or 'strands'); 404 for hairtypecode 0 (bald)."""
        glb = preview_asset(preview.hair_glb, hairtypecode)
        if glb is None:
            raise HTTPException(404, {'code': 'preview_asset_missing', 'message': 'Sem cabelo.'})
        return Response(glb, media_type='model/gltf-binary', headers=PREVIEW_CACHE)

    @app.get('/api/preview/hair/{hairtypecode}/color.png')
    def hair_color_preview(hairtypecode: int):
        """Grey hair texture, tinted by the viewer (first UV set)."""
        return Response(preview_asset(preview.hair_color_png, hairtypecode), media_type='image/png',
                        headers=PREVIEW_CACHE)

    @app.get('/api/preview/hair/{hairtypecode}/{part}.png')
    def hair_alpha_preview(hairtypecode: int, part: str = Path(..., pattern='^(cap|strands)$')):
        """Opacity of the cap (first UV set) or the strands (second UV set, an atlas of locks)."""
        return Response(preview_asset(preview.hair_alpha_png, hairtypecode, part), media_type='image/png',
                        headers=PREVIEW_CACHE)

    @app.get('/api/preview/eyes/{eyecolorcode}.png')
    def eyes_preview(eyecolorcode: int):
        return Response(preview_asset(preview.eyes_png, eyecolorcode), media_type='image/png', headers=PREVIEW_CACHE)

    @app.get('/api/preview/face.png')
    def face_preview(headtypecode: int = 0, eyebrowcode: int = 0, sideburnscode: int = 0, facialhaircolorcode: int = 0,
                     facialhairtypecode: int = 0, skintypecode: int = 0, skintonecode: int = 2):
        """Face texture (skin, eyebrows and beard baked in) the game picks for these codes."""
        appearance = {'headtypecode': headtypecode, 'eyebrowcode': eyebrowcode, 'sideburnscode': sideburnscode,
                      'facialhaircolorcode': facialhaircolorcode, 'facialhairtypecode': facialhairtypecode,
                      'skintypecode': skintypecode, 'skintonecode': skintonecode}
        return Response(preview_asset(preview.face_png, appearance), media_type='image/png', headers=PREVIEW_CACHE)

    @app.get('/api/preview/body/{part}/{code}.glb')
    def body_preview(code: int, part: str = Path(..., pattern='^(jersey|shorts|socks|arms|legs|shoes|gloves|top|bottom|streetsocks)$'),
                     collar: int = Query(0, ge=0, le=14)):
        """One body part of the team kit body; code = sleeve (jersey, arms), sock length (socks, legs) or shoe type;
        collar = jersey collar mesh (real kits)."""
        return Response(preview_asset(preview.body_part_glb, part, code, collar), media_type='model/gltf-binary',
                        headers=PREVIEW_CACHE)

    @app.get('/api/preview/glove/{code}.png')
    def glove_preview(code: int):
        """Goalkeeper glove texture (gkglovetypecode; 0, which has no file, shows type 1)."""
        return Response(preview_asset(preview.glove_png, code), media_type='image/png', headers=PREVIEW_CACHE)

    @app.get('/api/preview/street/{part}/{style}/{pattern}.png')
    def street_preview(style: int, pattern: int, part: str = Path(..., pattern='^(top|bottom|socks)$')):
        """Street clothes texture: RGB = color mask (primary/secondary/tertiary), alpha = shading."""
        return Response(preview_asset(preview.street_png, part, style, pattern), media_type='image/png',
                        headers=PREVIEW_CACHE)

    @app.get('/api/preview/street/{part}/{style}/{pattern}/crest.png')
    def street_crest_preview(style: int, pattern: int, part: str = Path(..., pattern='^(top|bottom|socks)$'),
                             crest: str | None = None):
        """Crest decal over a street piece (same UV as its texture; transparent when the pattern has no crest)."""
        crest_img = Image.open(project_image(crest)) if crest else None
        return Response(preview_asset(preview.street_crest_png, part, style, pattern, crest_img),
                        media_type='image/png')

    @app.get('/api/preview/skin/{tone}.png')
    def skin_preview(tone: int):
        return Response(preview_asset(preview.skin_png, tone), media_type='image/png', headers=PREVIEW_CACHE)

    @app.get('/api/preview/shoe/{shoe}.png')
    def shoe_preview(shoe: int):
        return Response(preview_asset(preview.shoe_png, shoe), media_type='image/png', headers=PREVIEW_CACHE)

    @app.get('/api/preview/kit/{part}.png')
    def kit_texture_preview(part: str = Path(..., pattern='^(jersey|shorts)$'),
                            color: str = Query(..., pattern=r'^\d{1,3},\d{1,3},\d{1,3}$'), crest: str | None = None,
                            number: int | None = Query(None, ge=0, le=99), name: str | None = None,
                            team: int | None = None, kind: int = Query(0, ge=0, le=1),
                            name_color: str | None = Query(None, pattern=r'^\d{1,3},\d{1,3},\d{1,3}$'),
                            number_color: int | None = None, shorts_number_color: int | None = None,
                            front: bool | None = None, shorts_number: bool | None = None,
                            name_font: int | None = None, number_font: int | None = None,
                            shorts_number_font: int | None = None, name_layout: int | None = None,
                            show_name: bool = True):
        """Team kit texture (solid color + crest decal, shaded) as the game draws it; shorts also cover the socks.
        With number/name, the player's name and numbers are printed like the game does (fsmod.kitprint) where the
        generic kit's template (kit.TEMPLATE_TEAM) has them, with the fonts, colors and placements of the teamkits
        row of `team` and `kind` (an edited original team, or a new team's template: the row the build copies);
        the other parameters are the kit's own choices (Team.kit_print), which win; show_name false = no name."""
        rgb = tuple(int(v) for v in color.split(','))
        if any(v > 255 for v in rgb):
            raise HTTPException(400, 'invalid color')
        crest_img = Image.open(project_image(crest)) if crest else None
        paint = None
        row = team_kit_row(team, kind) if (number is not None or name) and team is not None else None
        if row is not None:
            def pick(own, field):
                return row(field) if own is None else own

            def paint(img):
                kitprint.print_kit(
                    img, part, state.game, number=number, name=name if show_name else None,
                    rects=kitprint.positions(state.game, kit.TEMPLATE_TEAM, kind),
                    number_font=pick(number_font, 'numberfonttype'),
                    shorts_number_font=pick(shorts_number_font, 'shortsnumberfonttype'),
                    name_font=pick(name_font, 'jerseynamefonttype'), name_case=row('jerseybacknamefontcase'),
                    name_layout=pick(name_layout, 'jerseynamelayouttype'),
                    number_color=pick(number_color, 'numbercolor'),
                    shorts_number_color=pick(shorts_number_color, 'shortsnumbercolor'),
                    name_color=(tuple(int(v) for v in name_color.split(',')) if name_color
                                else tuple(row(f'jerseynamecolor{ch}') for ch in 'rgb')),
                    front_number=front if front is not None else row('jerseyfrontnumberplacementcode') == 1,
                    shorts_number=(shorts_number if shorts_number is not None
                                   else row('shortsnumberplacementcode') == 1))
        return Response(preview_asset(preview.kit_png, part, rgb, crest_img, paint), media_type='image/png')

    def team_kit_row(team, kind):
        """Getter of the fields of the teamkits row of a team and kit kind (0 home, 1 away; the home one when the
        team has no such kind), or None when the team has no kit rows."""
        c = state.catalog()
        kits = c.db.table('teamkits')
        rows = {c.db.get(kits, r, 'teamkittypetechid'): r for r in kits.records
                if c.db.get(kits, r, 'teamtechid') == team}
        row = rows.get(kind, rows.get(0))
        return None if row is None else (lambda f: c.db.get(kits, row, f))

    @app.get('/api/preview/real-kit/{part}.png')
    def real_kit_texture_preview(image: str, part: str = Path(..., pattern='^(jersey|shorts)$'),
                                 number: int | None = None, name: str | None = None, team: int | None = None,
                                 kind: int = 0, name_color: str = '255,255,255', number_color: int = 1,
                                 shorts_number_color: int = 1, front: bool = False, shorts_number: bool = False,
                                 jersey: str | None = None, loaded: str | None = None, name_font: int | None = None,
                                 number_font: int | None = None, shorts_number_font: int | None = None,
                                 name_layout: int | None = None, show_name: bool = True,
                                 name_font_file: str | None = None, number_font_file: str | None = None,
                                 shorts_number_font_file: str | None = None,
                                 positions: str | None = Query(None, pattern=r'^-?[\d.]+(,-?[\d.]+){31}$')):
        """Real kit texture (project PNG of a FIFA 14-16 kit) as the game draws it; shorts also cover the socks.
        With number/name, the player's name and numbers are printed like the game does (fsmod.kitprint): fonts from
        the teamkits row of `team` (an original team, or a new team's template) and `kind` unless the kit sets them
        (name_font, number_font, shorts_number_font, name_layout: 1 = arc); positions of the game's own kit when `jersey` is still the one
        loaded from the game (its SHA-1 = `loaded`), else the kit's own (`positions`: 8 rectangles, 32 numbers in
        kit.REAL_POSITIONS order) or the real kits' table, without the name when show_name is false; the kit's own
        fonts (name_font_file, number_font_file, shorts_number_font_file: project files under fonts/) win."""
        img = Image.open(project_image(image))
        if (number is not None or name) and team is not None:
            c = state.catalog()
            kits = c.db.table('teamkits')
            rows = {c.db.get(kits, r, 'teamkittypetechid'): r for r in kits.records
                    if c.db.get(kits, r, 'teamtechid') == team}
            row = rows.get(kind, rows.get(0))
            if row is not None:
                same = loaded and jersey and original_team.image_sha1(state.store.folder, jersey) == loaded
                get = lambda f: c.db.get(kits, row, f)  # noqa: E731
                own = {}
                for key, relative in (('name', name_font_file), ('number', number_font_file),
                                      ('shorts', shorts_number_font_file)):
                    if relative:
                        try:
                            with open(state.store.font_file_path(relative), 'rb') as f:
                                data = f.read()
                            own[key] = kitfonts.decode(data) if key == 'name' else kitfonts.preview_digits(data)
                        except (OSError, ValueError):
                            pass  # a missing or broken font file: the game font
                values = [float(v) for v in positions.split(',')] if positions else None
                table = [values[i:i + 4] for i in range(0, 32, 4)] if values else None
                img = kitprint.print_kit(
                    img.convert('RGBA'), part, state.game, number=number, name=name,
                    rects=kitprint.positions(state.game, team if same else None, kind, table, show_name),
                    number_font=get('numberfonttype') if number_font is None else number_font,
                    shorts_number_font=get('shortsnumberfonttype') if shorts_number_font is None else shorts_number_font,
                    name_font=get('jerseynamefonttype') if name_font is None else name_font,
                    name_case=get('jerseybacknamefontcase'),
                    name_layout=get('jerseynamelayouttype') if name_layout is None else name_layout,
                    name_font_data=own.get('name'), number_glyphs=own.get('number'),
                    shorts_number_glyphs=own.get('shorts'),
                    number_color=number_color, shorts_number_color=shorts_number_color,
                    name_color=tuple(int(v) for v in name_color.split(',')), front_number=front,
                    shorts_number=shorts_number)
        return Response(preview_asset(preview.real_kit_png, part, img), media_type='image/png')

    # ---------------------------------------------------------------- patch
    @app.post('/api/patch/build')
    def build():
        project = load_project()
        issues = issues_for(project, raw=True)
        if validation.has_errors(issues):
            raise HTTPException(422, {'code': 'project_has_errors', 'issues': [issue_json(i) for i in issues],
                                      'message': 'Corrija os erros do projeto antes de gerar o patch.'})
        with state.build_lock:
            state.build_cancel.clear()
            cache = buildcache.BuildCache(state.build_cache_dir)
            prog = state.build_progress = {'running': True, 'steps': list(builder.BUILD_STEPS), 'step': None,
                                           'done': 0, 'total': 0, 'message': '', 'started_at': time.time(),
                                           'finished_at': None, 'error': None, 'item': None,
                                           'stopping': False, 'cancelled': False, 'cache': {'reused': 0, 'made': 0}}

            def progress(step, done, total, kind=None, name=None):
                # item: what the 'images' step waits for (a face, a kit...); cache: entries reused / made so far
                prog.update(step=step, done=done, total=total, item={'kind': kind, 'name': name} if kind else None,
                            cache={'reused': cache.hits, 'made': cache.misses})

            def log(line):
                if not line.startswith(' '):  # leagues / teams / summary, not every player and file
                    prog['message'] = line

            try:
                result = build_patch(project, state.store, state.game, state.patch_dir, log=log, progress=progress,
                                     boot_converter=state.boots.converter, glove_converter=state.gloves.converter,
                                     ball_converter=state.balls.converter,
                                     worker_count=workers.plan(state.config.build_cores,
                                                               state.config.build_memory_percent),
                                     cache=cache, cancel=state.build_cancel)
            except builder.BuildCancelled:
                prog['cancelled'] = True
                raise HTTPException(409, {'code': 'build_cancelled', 'message': 'Geração do patch interrompida.',
                                          'cache_files': cache.hits + cache.misses})
            except builder.BuildError as e:
                prog['error'] = str(e)
                raise HTTPException(422, {'code': 'build_failed', 'entity': e.entity, 'message': str(e)})
            except Exception as e:
                prog['error'] = str(e)
                raise
            finally:
                prog.update(running=False, finished_at=time.time())
        return {'log': result.log, 'assigned_league_ids': result.assigned_league_ids,
                # for "N files, X new and Y reused from the cache, in T": files of the patch the cache gave, and the
                # build's time in seconds
                'cache_reused_files': cache.reused_files,
                'duration_s': round(prog['finished_at'] - prog['started_at'], 1),
                'assigned_team_ids': result.assigned_team_ids,
                'assigned_player_ids': result.assigned_player_ids,
                'assigned_boot_codes': result.assigned_boot_codes,
                'assigned_glove_codes': result.assigned_glove_codes,
                'assigned_ball_codes': result.assigned_ball_codes,
                'patch': patch_status(state.store, state.patch_dir)}

    @app.post('/api/patch/build/cancel')
    def cancel_build():
        """Asks the running build to stop. It stops at its next check, after the faces being converted end (they
        go to the build cache, like everything converted before: building again starts from there)."""
        if not state.build_progress.get('running'):
            return {'stopping': False}
        state.build_cancel.set()
        state.build_progress['stopping'] = True
        return {'stopping': True}

    @app.get('/api/patch/progress')
    def build_progress():
        """Where the current (or last) build is: step (builder.BUILD_STEPS), done/total of that step, last message."""
        prog = dict(state.build_progress)
        if prog.get('started_at'):
            prog['elapsed'] = round((prog['finished_at'] or time.time()) - prog['started_at'], 1)
        return prog

    def game_action(fn, *args, **kwargs):
        if not state.originals.state()['verified']:
            raise HTTPException(409, {'code': 'originals_not_verified',
                                      'message': 'Os arquivos originais do app mudaram: refaça a configuração inicial.'})
        try:
            return fn(*args, **kwargs)
        except (InstallError, game_setup.SetupError) as e:
            raise HTTPException(409, {'code': str(e), 'message': INSTALL_ERROR_TEXT.get(str(e), str(e))})

    def tracked_game_action(action, fn, *args):
        """game_action with its progress in state.install_progress (the install / uninstall screen polls it)."""
        prog = state.install_progress = {'running': True, 'action': action, 'phase': None, 'done': 0, 'total': 0,
                                         'name': None, 'bytes_done': 0, 'bytes_total': 0, 'started_at': time.time(),
                                         'finished_at': None}

        def progress(phase, done=0, total=0, name=None, bytes_done=0, bytes_total=0):
            # a phase without counts ('save') keeps the last ones: the screen still shows the files copied
            prog.update(phase=phase, name=name)
            if total:
                prog.update(done=done, total=total)
            if bytes_total:
                prog.update(bytes_done=bytes_done, bytes_total=bytes_total)

        try:
            return game_action(fn, *args, progress=progress)
        finally:
            prog.update(running=False, finished_at=time.time())

    @app.post('/api/patch/install')
    def install_patch():
        """Copies the patch into the game and deletes the save (the game makes a new one)."""
        cfg = state.config
        if game_setup.is_street12_nx_game(cfg.game_dir):
            raise HTTPException(409, {'code': 'switch_export_only',
                                      'message': INSTALL_ERROR_TEXT['switch_export_only']})
        if not patch_status(state.store, state.patch_dir)['up_to_date']:
            raise HTTPException(409, {'code': 'patch_outdated', 'message': 'O patch está desatualizado; gere de novo antes de instalar.'})
        return tracked_game_action('install', install, state.patch_dir, cfg.game_dir, cfg.backups_dir,
                                   state.game.folder, cfg.save_dir)

    @app.post('/api/patch/uninstall')
    def uninstall_patch():
        """Puts the game's original files back, removes what the patch added and deletes the save."""
        cfg = state.config
        return tracked_game_action('uninstall', uninstall, cfg.game_dir, state.game.folder, cfg.save_dir)

    @app.get('/api/patch/install/progress')
    def install_progress():
        """Where the current (or last) install / uninstall is: phase, file done/total and its name, bytes copied."""
        prog = dict(state.install_progress)
        if prog.get('started_at'):
            prog['elapsed'] = round((prog['finished_at'] or time.time()) - prog['started_at'], 1)
        return prog

    @app.post('/api/patch/export')
    def export():
        """Exports a game-root zip or the ready-to-copy Street12-NX SD-card layout."""
        if not patch_status(state.store, state.patch_dir)['up_to_date']:
            raise HTTPException(409, {'code': 'patch_outdated', 'message': 'O patch está desatualizado; gere de novo antes de exportar.'})
        path = save_file('patch-fifa-street.zip', title='Exportar patch')
        if not path:
            return {'path': None}
        try:
            target = 'street12-nx' if game_setup.is_street12_nx_game(state.config.game_dir) else 'game'
            return export_patch(state.patch_dir, path, target=target)
        except InstallError as e:
            raise HTTPException(409, {'code': str(e), 'message': INSTALL_ERROR_TEXT.get(str(e), str(e))})

    @app.post('/api/save/delete')
    def delete_save():
        """Deletes the game's save (no copy); the game creates a new one from the database."""
        try:
            return {'removed': game_setup.delete_save(state.config.save_dir)}
        except game_setup.SetupError as e:
            raise HTTPException(409, {'code': str(e), 'message': INSTALL_ERROR_TEXT.get(str(e), str(e))})

    # ---------------------------------------------------------------- logs and support
    class ClientLog(BaseModel):
        level: str = Field('error', pattern='^(error|warning|info)$')
        message: str = Field(max_length=4000)
        detail: str | None = Field(None, max_length=20000)
        page: str | None = Field(None, max_length=500)

    @app.post('/api/log')
    def client_log(entry: ClientLog):
        """Errors of the interface (React, failed requests, browser exceptions) into the backend log."""
        text = f'interface: {entry.message}' + (f' [{entry.page}]' if entry.page else '')
        if entry.detail:
            text += '\n' + entry.detail
        log.log(logging.getLevelName(entry.level.upper()), text)
        return {'ok': True}

    def report_sections():
        """The app's side of the support report; each part on its own, so a broken one does not hide the rest."""
        def part(fn):
            try:
                return fn()
            except Exception as e:  # noqa: BLE001 (the report says what failed)
                return [f'(failed: {type(e).__name__}: {e})']

        def setup():
            st = setup_state()
            return [f'setup required: {st["required"]} {st["reasons"]}',
                    f'originals: verified={st["originals"].get("verified")} folder={state.game.folder}',
                    f'missing original files: {state.game.missing_files()}',
                    f'ReStreet: {st["game"]["version"]} (tested: {st["game"]["tested"]})']

        def project():
            store = state.store
            lines = [f'file: {store.path} (exists: {store.exists()})']
            if store.exists():
                lines.append(f'size: {os.path.getsize(store.path)} bytes')
                p = store.load()
                lines.append(f'leagues {len(p.leagues)} | teams {len(p.teams)} | players {len(p.players)}')
            return lines

        def patch():
            last = {k: v for k, v in state.build_progress.items() if k != 'steps'}
            return [f'folder: {state.patch_dir}', f'status: {patch_status(state.store, state.patch_dir)}',
                    f'last build: {last}']

        return {'settings': part(lambda: [f'{k}: {v}' for k, v in state.config.model_dump().items()]),
                'setup': part(setup), 'project': part(project), 'patch': part(patch)}

    @app.get('/api/logs/report')
    def logs_report():
        """Plain-text report for support: machine, settings, setup, project, patch and the end of the log files."""
        return PlainTextResponse(diagnostics.report(report_sections()))

    @app.get('/api/logs')
    def logs_info():
        return {'folder': settings.LOG_DIR, 'files': diagnostics.log_files()}

    @app.post('/api/logs/open')
    def logs_open():
        """Opens the log folder in the Windows Explorer (desktop app; development logs to the console)."""
        if not diagnostics.log_files():
            raise HTTPException(404, {'code': 'logs_not_found', 'message': 'Ainda não há arquivos de log.'})
        os.startfile(settings.LOG_DIR)
        return {'folder': settings.LOG_DIR}

    # ---------------------------------------------------------------- frontend (built files)
    # single-page app: real files are served as-is, any other non-API path gets index.html
    if os.path.isdir(settings.FRONTEND_DIST):
        assets = os.path.join(settings.FRONTEND_DIST, 'assets')
        if os.path.isdir(assets):
            app.mount('/assets', StaticFiles(directory=assets), name='assets')

        @app.get('/{path:path}', include_in_schema=False)
        def frontend(path: str):
            if path.startswith('api/'):
                raise HTTPException(404)
            full = os.path.abspath(os.path.join(settings.FRONTEND_DIST, path))
            if path and full.startswith(os.path.abspath(settings.FRONTEND_DIST)) and os.path.isfile(full):
                return FileResponse(full)
            # never cached: after an update the browser must load the new bundle (assets have hashed names)
            return FileResponse(os.path.join(settings.FRONTEND_DIST, 'index.html'), headers={'Cache-Control': 'no-cache'})

    return app


app = create_app() if os.environ.get('FSMOD_NO_DEFAULT_APP') != '1' else None
