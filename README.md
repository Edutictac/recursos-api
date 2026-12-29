# Recursos API

API REST (FastAPI + SQLite) per a la PWA del Banc de recursos. Substitueix
Firebase (Firestore + Authentication, projecte `edubibliojocs`) des de 2026-09.

Usa `edutictac-community` com a nucli comú per a connexió SQLite, rate limit,
cookies firmades, client OIDC i router de comunitat. La lògica pròpia del Banc
de recursos (índex federat i integracions educatives) continua en aquest servei.

## Endpoints

- `GET  /api/health`
- `GET  /api/preferences` - favorits, valoracions, avisos, resums agregats i flag admin.
- `GET  /api/teacher/favorites` - recursos complets favorits del docent autenticat.
- `POST /api/teacher/documents` - puja un document privat del docent (PDF, Word,
  ODT, presentacions, fulls de càlcul o TXT; màxim 25 MB).
- `GET  /api/documents/{id}/download` - serveix un document pujat per a una
  assignació d'aula.
- `GET  /api/internal/documents/{id}` - diu a Commons, amb el testimoni
  d'aplicació, qui va pujar un document: només eixa persona el pot assignar.
- `POST /api/favorites/toggle` `{ game_key }`
- `POST /api/ratings` `{ game_key, value }` (amb lògica de toggle 1-5)
- `POST /api/reports` `{ game_key }` (activitat trencada)
- `GET  /api/submissions`
- `POST /api/submissions` `{ title, url, notes, area, language, name }`
- `GET  /api/auth/login` - inicia sessió amb Authentik
- `GET  /api/auth/logout` - tanca sessió local
- `GET  /api/auth/me` - estat de sessió OIDC
- `POST /api/student/login` - inicia sessió amb credencial pseudònima EduTicTac ID
- `POST /api/student/logout` - tanca sessió d'alumnat
- `POST /api/teacher/student-batches` `{ count, pin_length }` - genera credencials pseudònimes per a professorat autenticat
- `GET  /api/teacher/student-identities/by-code/{public_code}` - localitza una credencial activa per regenerar el PIN
- `POST /api/teacher/activity-assignments` - crea una activitat proposada pel docent per separar resultats per context
- `GET  /api/teacher/activity-assignments` - llista activitats proposades pel docent
- `GET  /api/teacher/activity-assignments/{id}/results` - informe mínim de resultats per activitat proposada
- `POST /api/admin/resources/hide` `{ game_key }` - oculta un recurs del llistat públic
- `GET  /api/resources` - índex federat de recursos (cerca + filtres)
- `POST /api/integrations/recursos/activities/{id}/publish` - ingesta
  autenticada e idempotente d'activitats H5P públiques de Play
- `GET  /api/integrations/recursos/activities/{id}` - estat de sincronització
  d'una activitat de Play
- `POST /api/integrations/recursos/activities/{id}/unpublish` - retirada
  autenticada d'una activitat de Play
- `GET  /api/admin/sources` - estat de les fonts de recursos (requereix admin)

L'exportació estàtica inclou `indexed_at` per ordenar els recursos per data
d'indexació. Les actualitzacions conserven aquesta data; els valors històrics
poden correspondre a una actualització anterior a aquest canvi.

Identitat anònima per cookie firmada (HMAC, sense Google). El mode admin
s'activa en iniciar sessió amb Authentik si el correu OIDC figura en
`OIDC_ADMIN_EMAILS`. L'alumnat pot iniciar sessió amb una credencial pseudònima
EduTicTac ID (`public_code + PIN`); el backend només guarda la sessió local
`student:<codi>:<identity_id>` per a favorits, valoracions i avisos.

## Nucli comú

Dependència estable actual:

```txt
edutictac-community @ git+https://git.edutictac.es/Edutictac/edutictac-community.git@v0.1.4
```

Components reutilitzats:

- `edutictac_community.db.connect` per a SQLite amb WAL.
- `edutictac_community.ratelimit.RateLimiter` per a límits en memòria.
- `edutictac_community.session.SignedSession` per a cookies HMAC.
- `edutictac_community.oidc.OIDCClient` per a Authentik/OIDC.
- `edutictac_community.community.create_community_router` per a favorits,
  valoracions, avisos i ocultació admin, configurat amb `game_key`.

El router comú es munta amb `key_field="game_key"`,
`db_key_column="game_key"` i `admin_hide_path="/admin/resources/hide"`, de
manera que la PWA i les taules SQLite existents no canvien.

## Desplegament

Codi en `/opt/recursos-api`, servei systemd `recursos-api.service`
(uvicorn `127.0.0.1:8004`), exposat en `recursos.edutictac.es/api/`.
Variables d'entorn en `/etc/recursos-api.env`:

```txt
RECURSOS_SECRET=...
RECURSOS_DB=/var/lib/recursos-api/recursos.db
OIDC_ISSUER=https://id.edutictac.es/application/o/<slug>/
OIDC_CLIENT_ID=...
OIDC_CLIENT_SECRET=...
OIDC_REDIRECT_URI=https://recursos.edutictac.es/api/auth/callback
OIDC_SCOPE=openid
OIDC_ADMIN_SUBS=...
OIDC_ADMIN_EMAILS=...
EDUTICTAC_ID_API_URL=http://127.0.0.1:8005
EDUTICTAC_ID_TEACHER_TOKEN=...
PLAY_INGEST_TOKEN=...
PLAY_ALLOWED_HOSTS=edutictac.es,play.edutictac.es
```

Els secrets d'OIDC i sessió es guarden fora del repositori, en el fitxer
d'entorn del servei.

### Sessió central d'EduTicTac

Amb `RECURSOS_CENTRAL_SESSION=1` el Banc reconeix la sessió de Commons:

- Reenvia les galetes centrals (`edutictac_oidc`, `edutictac_id`) a l'id-api per la
  xarxa interna (`EDUTICTAC_ID_API_URL` + `EDUTICTAC_ID_APP_TOKEN`,
  `GET /api/internal/session/resolve`) i rep la identitat estable. Mai valida les
  galetes pel seu compte; si l'id-api no respon, ningú queda identificat.
- Els docents continuen sent `oidc:<sub>` (Authentik usa `hashed_user_id`, el mateix
  `sub` en tots els proveïdors) i l'alumnat `student:<codi>:<id>`: no cal migrar dades.
- Admin: rol `administrador` de Commons o `sub` en `OIDC_ADMIN_SUBS` (Commons no
  rep el correu, així que `OIDC_ADMIN_EMAILS` deixa de servir en este mode).
- En entrar, els favorits, valoracions i avisos anònims del navegador passen al
  compte (sense duplicar-los i corregint els resums) i la galeta anònima s'esborra.
- `/api/auth/login` porta al login de Commons (`RECURSOS_COMMONS_URL`, per defecte
  `https://commons.edutictac.es`) i les sessions pròpies antigues de docent o alumne
  deixen de valdre. `/api/student/login` respon 409: l'alumnat entra en Commons.
- Tornar arrere: `RECURSOS_CENTRAL_SESSION=0` recupera el login propi del Banc.

En un aula Commons que publica Play per HTTP, configura també `PLAY_PUBLIC_URL`
amb l'adreça real (per exemple `http://edutictac.local:8084`) i inclou el seu
host en `PLAY_ALLOWED_HOSTS`. Només s'admet HTTP per eixe origen exacte
(host i port), a més de la compatibilitat local amb localhost/127.0.0.1.
Sense esta configuració es continua exigint HTTPS als altres hosts.

## Dades migrades

`seed.json` conté les dades exportades de Firestore el 2026-09-04:
`ratingSummary` (11), `brokenReports` (28) i `submissions` (1). S'insereixen en
la primera inicialització de la base de dades (si la taula està buida).

## Índex federat de recursos

A més de favorits/valoracions, aquest backend allotja l'índex federat de
recursos educatius oberts que alimentarà `recursos.edutictac.es`.

- Proveïdors: `jclic`, `h5p`, `scorm`, `eduhoot` (paquet `app/providers/`).
- Model comú `Resource` + `SyncRun` (SQLite, taules `resources` i `sync_runs`).
- CLI de sincronització:

```bash
python -m app.cli sync jclic|h5p|scorm|eduhoot|all
python -m app.cli sync scorm --url https://.../paquet.zip
python -m app.cli stats
python -m app.cli sources
```

- Cerca unificada en `GET /api/resources` amb filtres (`q`, `provider`,
  `format`, `subject`, `stage`, `language`, `license`, `license_known`).
- Play usa el proveïdor `edutictac-play` amb `external_id` estable
  `edutictac-play:{activity_id}`. La ingesta només s'activa si es configura
  `PLAY_INGEST_TOKEN`; el token viatja com `Authorization: Bearer ...`.
- Les activitats privades o de classe es rebutgen. La retirada només marca el
  recurs com a inactiu, de manera que els favorits i l'històric no es perden.
- Documentació completa i fonts verificades: vegeu
  `docs/resource-indexers.md` en el repositori del frontend (`sasogu/recursos`).

Tests: `python -m pytest tests/` (requereix `httpx`, `defusedxml`, `pytest`).

## Llicència

GNU Affero General Public License v3.0 (AGPL-3.0).


## Publicacions de Llibres

`app/books.py` reutilitza la mateixa SQLite: fitxa `Resource`, metadades i fitxers
públics s'actualitzen en una transacció. No es necessita un servei nou.
`GET /api/llibres/books` i `/api/llibres/public/{id}/{path}` són públics.
`/api/internal/llibres/{draft}` exigeix el token d'aplicació existent i la identitat
individual proporcionada pel proxy de Commons; no s'ha de cridar des del navegador.
El servidor genera HTML sense JavaScript a partir de pàgines SVG validades i PNG
normalitzats. L'editable `.elpx` és un adjunt opcional; no s'executa.

Variables: `LLIBRES_PUBLIC_BASE_URL` (origen HTTP/S públic del banc, sense ruta) i
`LLIBRES_PUBLIC_MAX_BYTES` (quota global, 2 GiB per defecte). El volum `/data`
existent conserva tot el contingut en `recursos.db`; incloure'l en les còpies de
seguretat mitjançant SQLite backup. Retirar elimina els BLOB públics i desactiva la
fitxa. El codi corresponent es descarrega en `/api/llibres/source.zip`.

El contracte complet i l'activació estan documentats en
`edutictac-llibres/docs/RESOURCE_PUBLICATION.md`. Proves: `pytest -q tests/test_books.py`.

Les revisions de l’alumnat es guarden privades en `llibres_submissions` i
`llibres_review_files`, en la mateixa SQLite. L’aprovació publica la còpia exacta
i registra la decisió en una transacció. `app/book_reviews.py` només accepta la
identitat i l’aula verificades pel proxy de Commons. La quota inclou fitxers
públics i privats. Proves addicionals: `pytest -q tests/test_book_reviews.py`.

## Publicacions d’EduCrea

`app/educrea.py` publica activitats interactives de plantilla d’EduCrea. El
servidor d’EduCrea envia un ZIP amb `banc.json` i un `index.html` autocontingut
(estils, scripts, dades, imatges i àudios ja incrustats); el Banc no accepta
fitxers solts ni recursos externs. La publicació queda **pendent de revisió** i
només es publica en aprovar-se. La URL pública és
`/api/educrea/public/{id}/index.html` amb CSP `sandbox allow-scripts`, sense
`allow-same-origin`; en aprovar-se també s’indexa com a `edutictac-educrea`.

Variables: `RECURSOS_EDUCREA_INGEST_TOKEN` (ingesta des d’EduCrea),
`RECURSOS_EDUCREA_REVIEW_TOKEN` (revisió; si falta, usa el d’ingesta) i
`EDUCREA_PUBLIC_BASE_URL` (origen públic, per defecte `RECURSOS_APP_URL`).
`RECURSOS_EDUCREA_INGEST_TOKEN` i el capçal `X-Educrea-Publisher` autentiquen
l’autor; el navegador no crida aquests endpoints. L’administració pot revisar
des del panell del Banc (`/api/admin/educrea/reviews`, només amb sessió admin):
llistat, previsualització aïllada, aprovar o retornar amb motiu. Proves:
`pytest -q tests/test_educrea.py`.

`GET /api/integrations/educrea/taxonomy` retorna les àrees i etapes canòniques
del Banc perquè EduCrea les oferisca al formulari de publicació. En aprovar-se,
`banc.json` aporta `subject` i `educational_stage`; el subject es normalitza a
una àrea canònica i l’etapa es desa també a `educational_level` perquè els
filtres del catàleg funcionen.

## Paquets web del professorat

Els docents amb sessió publiquen directament aplicacions d’un sol fitxer HTML o
paquets `.zip` (web o SCORM), `.elpx` (eXeLearning) i `.h5p`, de fins a 20 MB
(`RECURSOS_PACKAGES_MAX_BYTES`). Els reprodueix el Visor Web-ZIP d’EduTicTac
(`RECURSOS_VIEWER_URL`, per defecte `https://visor.edutictac.es`), en un altre
subdomini i sense galetes, perquè el codi dels paquets no puga actuar amb la
sessió del Banc.

- `POST /api/teacher/packages`: cos = fitxer; capçaleres codificades en URL
  `X-Upload-Filename`, `X-Upload-Title`, `X-Upload-Description`,
  `X-Upload-Subject`, `X-Upload-Stage`, `X-Upload-Language`, `X-Upload-License`
  i `X-Upload-Author`. Es publica al moment (`provider=teacher-package`).
- `GET /api/teacher/packages`: paquets propis.
- `POST /api/teacher/packages/{id}/file`: substitueix el fitxer (només l’autor o
  un administrador).
- `DELETE /api/teacher/packages/{id}`: el retira del catàleg i esborra el fitxer.
- `GET /api/packages/{id}/{hash}.{zip|elpx|h5p}`: descàrrega pública per al visor,
  amb CORS només per a l’origen del visor i memòria cau `immutable`.

El servidor no descomprimeix ni serveix el contingut com a web: valida el ZIP
(`validate_zip`: mida, zip bomb, zip slip, profunditat), detecta SCORM amb
`imsmanifest.xml`, exigeix que un H5P porte les seues biblioteques (el visor no
consulta api.h5p.org) i guarda el fitxer pel seu SHA-256 en
`RECURSOS_PACKAGES_DIR`. Un HTML solt es guarda dins d’un ZIP amb `index.html`.
Cada versió té una URL distinta, perquè el visor no comprova versions noves.

## Catàleg local i exportació interna

Amb `EDUHOOT_LOCAL_CATALOG=1`, les activitats d’EduHoot es consulten al servei
local i no es reutilitzen els identificadors del catàleg públic descarregat.
La deduplicació usa el proveïdor i l’identificador, conservant altres recursos.

`POST /api/internal/export-catalog` regenera `games.json` i `games-home.json`
a partir de l’índex actual, incloses les etiquetes. Requerix l’autenticació amb
`RESOURCES_IMPORT_TOKEN` i una carpeta de destí configurada al servidor amb
`RECURSOS_EXPORT_DIR`; el client no pot triar la ruta. Sense configuració retorna
503 i sense autenticació vàlida retorna 401, sense escriure fitxers.

Proves: `pytest -q tests/test_local_eduhoot_catalog.py tests/test_catalog_export.py`.

## Trasllat de llibres públics entre instal·lacions locals

`scripts/migrate-public-books.py` trasllada únicament publicacions actives, les
seues fitxes i els fitxers del lector. No copia propostes privades, credencials
o preferències, ni substituïx altres recursos. Cal actualitzar primer la API de
destí i fer una còpia consistent de la SQLite amb permisos restringits.

```sh
python3 scripts/migrate-public-books.py --source /origen/recursos.db \
  --target /desti/recursos.db --public-base http://banc.local:8086
# Afegir --apply únicament després de revisar la simulació i la còpia de seguretat.
```

La simulació és el comportament per defecte. Els identificadors i revisions es
conserven; només s'adapta l'origen dels enllaços del lector. Repetir el trasllat
no duplica els llibres idèntics. Una revisió o fitxa diferent en destí atura tota
l'operació, sense sobreescriure-la. Les insercions es fan en una transacció i no
s'extrauen fitxers al sistema de fitxers. Es recomana fer-ho amb les publicacions
aturades; una publicació nova en origen requerirà una altra revisió de la còpia.

Proves: `pytest -q tests/test_public_book_migration.py`.

La ingesta autenticada de Play admite sus 13 tipos actuales, incluido Modo Reto.
Esto solo amplía el catálogo de tipos: se mantienen la autenticación de servidor,
la validación de origen, la visibilidad pública y la publicación idempotente.
La aprobación docente de actividades del alumnado se autoriza en Commons/Play;
el banco recibe únicamente publicaciones ya autorizadas por ese servicio.

El compilador de publicaciones de Llibres admite `es`, `ca`, `va`,
`ca-valencia` (compatibilidad) y `en`. Conserva el idioma en el catálogo y el
atributo `lang` del lector HTML, normalizando únicamente `va` a `ca-valencia`.
El lector inglés traduce sus controles de créditos y descarga. Los valores no
admitidos siguen rechazándose antes de publicar. No requiere migración de datos.

Producción: perfil Docker, preservación de datos, desactivación de datos de
prueba (`RECURSOS_SEED=0`), conexión con Commons y reversión en
[PRODUCTION_LLIBRES.md](docs/PRODUCTION_LLIBRES.md).

# Recursos afegits pel professorat

`POST /api/teacher/links` publica immediatament al catàleg un enllaç HTTP o HTTPS
d'un compte docent identificat (proveïdor `teacher-link`; el catàleg públic no
exposa l'identificador intern del compte).

`PATCH` i `DELETE /api/teacher/resources/{teacher-link|teacher-package}/{clau}`
permeten al docent propietari, o a l'administració, canviar el títol, la descripció
i (en els enllaços) l'URL, la matèria i l'idioma, o retirar el recurs del catàleg.

`POST /api/admin/submissions/{id}` amb `{"decision": "approve"|"reject"}` passa al
catàleg (com a `teacher-link`) o elimina un recurs afegit sense sessió.

## Comprovació dels enllaços de Gemini

En publicar o editar un enllaç compartit de Gemini, l'API consulta el servei local
`scripts/link-check-service.py` (unitat `recursos-link-check`, `127.0.0.1:8768`). El
servei l'obri amb el Chromium aïllat (`capture-interactive.py`). Si és una conversa i no
una aplicació, la publicació es rebutja amb `422 gemini_chat_not_resource`. Si és una
aplicació, es publica amb la miniatura ja capturada. Si el servei no respon, es publica
i la captura nocturna el revisa (i el marca com a «no és recurs» si cal).

## Avisos (Telegram)

Unitats en `deploy/systemd/` (instal·lades en `/etc/systemd/system/` del VPS):
`recursos-alert@.service` avisa quan falla `recursos-link-check` o `recursos-sync`
(`OnFailure=`); `recursos-health.timer` (cada 30 min, `scripts/recursos-health.py`)
avisa si el servei de comprovació no respon, si la captura nocturna fa més de 26 h que
no s'executa i, una sola vegada, de cada recurs publicat que no és educatiu (conversa de
Gemini). Els dilluns envia un «tot OK». Prova: `scripts/recursos-health.py --test`.
Les credencials es lligen de `~/.config/telegram-alert.env` (mai a la línia d'ordres).
