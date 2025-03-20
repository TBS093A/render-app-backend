--- tox things (
  ./render-app-backend/application_v2/tox.ini
  ./render-app-backend/application_v2/main.py
  ./render-app-backend/application_v2/.env.example
)

chciałbym aby aplikacja backend przyjmowała następujące zmienne środowiskowe, zdefiniuj dwa bliźniacze pliki .env oraz .env.example - ten drugi jest example file zapisywanym w repozytorium (są tam definicje zmiennych z value ustawionym na "" (pusty string)), natomiast ten pierwszy jest ignorowany przez gitignore ze względu na wrażlwą zawartość, oto jak powinno wyglądać zaczytywanie po stronie backendu:

```
SECRET_KEY = os.getenv("SECRET_KEY")
SECRET_KEY_ALGORITHM = os.getenv("SECRET_KEY_ALGORITHM", default="HS256")

AWS_ADMIN_ACCESS_KEY = os.getenv("AWS_ADMIN_ACCESS_KEY")
AWS_ADMIN_SECRET_KEY = os.getenv("AWS_ADMIN_SECRET_KEY")

MINIO_URL = os.getenv("MINIO_URL")
MINIO_ADMIN_ACCESS_KEY = os.getenv("MINIO_ADMIN_ACCESS_KEY")
MINIO_ADMIN_SECRET_KEY = os.getenv("MINIO_ADMIN_SECRET_KEY")

POSTGRESQL_URL = os.getenv("POSTGRESQL_URL")
POSTGRESQL_USERNAME = os.getenv("POSTGRESQL_USERNAME")
POSTGRESQL_PASSWORD = os.getenv("POSTGRESQL_PASSWORD")
POSTGRESQL_DB_NAME = os.getenv("POSTGRESQL_DB_NAME")

MONGODB_URL = os.getenv("MONGODB_URL")
MONGODB_DB_NAME = os.getenv("MONGODB_DB_NAME")

REDIS_URL = os.getenv("REDIS_URL")
```

natomiast te zmienne nie wygamgają swojej definicji w plikach .env & .env.example:

```
POSTGRESQL_URL = f"postgresql://{POSTGRESQL_USERNAME}:{POSTGRESQL_PASSWORD}@{POSTGRESQL_URL}/{POSTGRESQL_DB_NAME}"
MONGODB_URL = f"mongodb://{MONGODB_URL}/{MONGODB_DB_NAME}"
```

prosiłbym o niemodyfikowanie pliku .env. przy wszelkich zmianach zmieniaj wszystko inne. chciałbym abyś dodał brakujące zminne do passenv oraz env ustawione na {toxinidir}/.env w pliku tox.ini w sekcji [testenv]. tox work dir w sekcji [tox] powinien mieć również {toxinidir}/.tox oraz envlist jako py311. deps w sekcji [testenv] powinno prezentować się następująco:

```
    fastapi==0.105.0
    uvicorn==0.24.0.post1
    pydantic==2.2.1
    pymongo==4.11
    psycopg2-binary==2.9.7
    sqlalchemy==2.0.37
    ldap3==2.9.1
    passlib==1.7.4
    bcrypt==4.0.1
    python-jose==3.3.0
    python-multipart==0.0.5
    prometheus_client==0.21.1 
    requests==2.31.0
    pretty-errors==1.2.25
```

jeśli zauważysz jakieś różnice między zdefiniowanymi pakietami tutaj a tym co jest wymagane przez aplikacje backend - proszę wylistuj to tutaj, bez modyfikacji żadnych pakietów bezpośrednio - dopasuję dependecies samodzielnie.

commands w [testenv] ma być określone w taki sposób:

```
uvicorn main:app --reload --host 0.0.0.0 --port 9090 {posargs}
```

komenda ta jest uwarunkowana tym, że wygodniej mi się tak testuje aplikacje, a poza tym będzie hostowana na dockerze, stąd taka zabawa.

--- endpointy użytkownika [poprawki naniesione] (
  ./render-app-backend/application_v2/main.py
)

dodaj endpointy CRUD Rest, login (/token), logout (/logout) i rejestrację (/register) pod nowy obiekt: user. ma on być zorientowany w postgresql. 

chciałbym aby tabela usera wyglądała tak:

id: (defaultowy postgresowy)
login: string (unique)
password: string (hashed string - bcrypt)
email: string (unique)
avatar: string (img / blob saved as base64 string)
role: enum (USER / PRO_USER / ADMIN / SUPER_ADMIN)
is_active: boolean
is_banned: boolean
objections: string (optional)
aws_secret_key: string
aws_access_key: string
minio_secret_key: string
minio_access_key: string

odnośnie security, chciałbym aby ta tabela była powiązana z tabelą token w relacji 1 do wielu (1 użytkownik może mieć wiele tokenów):

id: (defaultowy postgresowy)
user_id: (wspomniana relacja)
expiration: date (najlepiej 3 godziny od wygenerowania tego tokenu podczas logowania)
token: string (JWT token pod weryfikacje)

chciałbym aby token był weryfikowany przy każdym endpoincie z wyjątkiem register (/register) / login (/token) / metrics (/metrics). weryfikacja ma się odbywać na zasadzie sprawdzenia czy dany token istnieje w tabeli token (po stringu czy jest równy) - jeśli tak to czy jest aktualny (na zasadzie wygenerowania daty sekundowej i porównanie jej z tym co jest w bazie).

chciałbym aby jakiś cronjob regularnie usuwał tokeny (co 3 godziny) które mają expiration date mniejsze niż aktualny czas (gdy po prostu są nieaktualne). uniemożliwi to zapchanie się bazy zbędnymi danymi.

endpointy:

login (/token) - ma odpowiadać za uwierzytelnianie użytkownika - niech przyjmuje form_data: OAuth2PasswordRequestForm. gdy wspomniany proces przebiega pomyślnie to endpoint ma zwracać {"access_token": access_token, "token_type": "bearer"}. token ma być zapisywany przy wywołaniu tego endpointa w bazie - będzie to przydatne przy weryfikacji sesji użytkownika w innych endpointach. token ma zawierać nazwę użytkownika (login), avatar, email oraz role. jeśli is_active usera jest false, powinno to  uniemożliwić logowanie się do aplikacji. jeśli is_banned jest true - powinno to uniemożliwić logowanie się do aplikacji.

logout (/logout) - ma odpowiadać za wylogowanie użytkownika z aplikacji, przy okazji usuwając token z bazy, który przeszedł weryfikację na wstępie. logout ma wylogowywać z pojedynczej sesji (tej sesji która jest związana z przesłanym tokenem). chciałbym aby poprzez wejściówkę pt. "all_devices=true" nastąpiło wylogowanie ze wszystkich sesji - czyli po prostu usunięcie wszystkich tokenów użytkownika z bazy.

register (/register) - ma odpowiadać za autoryzację użytkownika - ma przyjmować username (login), email oraz password - sprawdzać czy login lub email jest unikalny w całej bazie. gdy warunki się zgadzają - ma hashować hasło na bcrypt i użyć shashowanej formy w tworzeniu użytkownika w bazie z domyślną rolą USER i is_active=True oraz is_banned=Flase. dodatkowo endpoint ten powinien stworzyć nowe Access oraz Secret Keys w AWS dla S3 oraz Minio korzystając ze zmiennych środowiskowych ADMIN'a do AWS'a i MinIO. klucze te powinny być zapisane na odpowiednich polach w bazie. będą one przydatne przy endpointach wymagających operacji na storage. powinny one zezwalać na operację Read / Write tylko dla własnych rzeczy (tzn. do rzeczy utworzonych za pośrednictwem keyów o których mowa) - w ramach bezpieczeństwa.

read_user_me (/users/me) - ma zwracać wszystkie metadata usera z wyjątkiem objections, is_banned, is_active, password'a oraz wszystkich access i secret keyów (aws oraz minio). endpoint powinien uniemożliwać zobaczenie danych innych użytkowników niż obecnie zalogowany.

update_user (/users/me) - ma umożliwiać elastyczną / swobodną aktualizację wybranych fieldów usera wraz z opcjonalną zmianą hasła, która wymagała by jego potwierdzenia. pozwoli to na uniknięcie potrzeby aktualizacji wszystkich pól gdy użytkownik chce zmienić tylko jedno pole. chciałbym aby zmiana emaila również wymagała potwierdzenia akcji hasłem. login powinien być uniemożliwiony do zmiany. endpoint powinen pozwalać również dodać / zmienić avatar użytkownika - prosiłbym o przyjmowanie zdjęcia + jego kompresję do 5 MB oraz zapis w bazie jako ciąg znaków base64. change password czyli new_password oczywiście jeśli przejdzie weryfikacje (gdy użytkownik poda również stare hasło (old_password) w celu potwierdzenia zmiany) powinno być hashowane w taki sam sposób jak w rejestracji i zaaktualizowane w bazie. użytkownik nie może mieć możliwości modyfikacji / zobaczenia access oraz secret keyów (AWS oraz MinIO) / objections / is_banned / is_active / role.

delete_user (/users/me) - powinien usunąć konto. endpoint powinien uniemożliwać usunięcie innych użytkowników niż obecnie zalogowany. usuwanie powinno również usunąć wszelkie tokeny z bazy. usuwanie konta powinno wymagać przesłanie hasła i zweryfikowania go.

read_users (/admin/users) - pozwala zobaczyć listę użytkowników. chciałbym aby ten endpoint zwracał spaginowaną listę (przyjmowanie parametrów page + limit) z bazy. proszę aby paginacja była stosowana w zapytaniu - nie obrabiać żadnych list po stronie backendu (bo zajedzie aplikacje). endpoint powinen umożliwiać to tylko użytkownikom o roli ADMIN. lista powinna również zawierać hash password'a z bazy / access keye i secret keye (AWS / MINIO) / is_banned / is_active / objections.

read_user (/admin/users/{user_id}) - pozwala zobaczyć konkretnego użytkownika. endpoint powinen umożliwiać to tylko użytkownikom o roli ADMIN i SUPER_ADMIN. tutaj również powinno być umożliwione zobaczenie password'a / access keyów / secret keyów / is_banned / is_active / objections..

update_user_admin (/admin/users/{user_id}) - pozwala wyedytować dowolnego użytkownika na podobnej zasadzie co w update_user. z tą różnicą że może tego dokonać dowolny user o roli ADMIN lub SUPER_ADMIN. operacja ta nie powinna wymagać od admina hasła. operacja ta nie może zezwalać na edycję innych użytkowników z rolą ADMIN i SUPER_ADMIN. SUPER_ADMIN powinien mieć możliwość edycji wszystkich użytkowników o wszystkich rolach. tutaj uwzględnij możliwość modyfikacji password'a (który byłby hashowany jak w rejestracji) oraz access i secret keyów (AWS / MinIO) / is_banned / is_active / objections.

delete_user_admin (/admin/users/{user_id}) - powinno pozwalać na usunięcie dowolnego użytkownika z bazy. usunięcie użytkownika powinno usunąć również wszystkie jego tokeny z bazy. endpoint powinien uniemożliwiać usuwania innych adminów z bazy. SUPER_ADMIN powinien mieć możliwość usuwania wszystkich użytkowników o wszystkich rolach (USER / PRO_USER / ADMIN)

# poprawki:

	(wykonane) 1. wygenerować logikę odpowiadającą za rejestrację nowych tokenów, musimy zdefiniować konkretną logikę pod boto3 i pod MinIO. czy możesz wygenerować logikę dotyczącą tworzenia credentiali w IAM z użyciem tokenów administracyjnych? chodzi o powiązanie kluczy z kontem użytkownika w naszym serwisie:
```python
def create_aws_credentials():
    # TODO: Implement AWS credentials creation using boto3
    # This is a placeholder that should be implemented with actual AWS API calls
    return {
        "access_key": secrets.token_urlsafe(32),
        "secret_key": secrets.token_urlsafe(32)
    }

def create_minio_credentials():
    # TODO: Implement MinIO credentials creation
    # This is a placeholder that should be implemented with actual MinIO API calls
    return {
        "access_key": secrets.token_urlsafe(32),
        "secret_key": secrets.token_urlsafe(32)
    }
```

	(wykonane) 2. czy możesz zmodyfikować sposób weryfikacji tokenów? chodzi mi o to aby utworzyć jeszcze listę endpointów / websocketów które wymagają sprawdzenia tokenu server'a zamiast tokenu użytkownika. rozpatrz również opcję weryfikacji obu sesji alternatywnie (tokenu użytkownika + tokenu servera) - endpointy / websockety w tej logice rozpoznają jakie akcje mogą być wykonane na podstawie otrzymanego tokenu:

```python
# Token verification middleware
@app.middleware("http")
async def verify_token_middleware(request: Request, call_next):
    # Lista endpointów, które nie wymagają żadnego tokenu
    public_paths = ["/register", "/token", "/metrics", "/docs", "/redoc", "/openapi.json"]
    # Lista endpointów, które wymagają tylko tokenu server'a
    server_paths = ["pop_task", "websocket_task_new_notifications", "websocket_task_updates_notifications", "self_update_server"]
    # Lista endpointów, które wymagają tokenu użytkownika i server'a (zmieniają logikę w zależności od otrzymanego tokenu)
    mixed_paths = ["websocket_server_health", "websocket_server_tasks"]
	
    
    if request.url.path not in public_paths:
        authorization = request.headers.get("Authorization")
        if not authorization or not authorization.startswith("Bearer "):
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing or invalid token"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        
        token = authorization.split(" ")[1]
        db = SessionLocal()
        try:
            user = verify_token(token, db)
            if not user:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid or expired token"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            # Dodaj użytkownika do request.state dla późniejszego użycia
            request.state.user = user
        finally:
            db.close()
    
    response = await call_next(request)
    return response
```

	server_token powinien być tak samo jak token użytkownika - ukryty w nagłówku requesta. server_token znajduje się w rekordach tabeli Server w postgresql.

    usuń starą weryfikcację tokenów z logiki endpointów / websocketów wymienionych w mixed_paths:
```
    server = verify_server_token(token, db)
    if not server:
        await websocket.close(code=4003, reason="Invalid server token")
        return
```

    gdyż nowa logika `verify_token_middleware` całkowicie to zastępuje.

--- endpointy modelu 3d [dodane] (
  ./render-app-backend/application_v2/main.py
)

dodaj endpointy CRUD Rest pod nowy obiekt: ThreeDModel. ma on być zorientowany w postgresql. 

chciałbym aby tabela ThreeDModel wyglądała tak:

id: (defaultowe postgresowe)
user_id: (relacja 1 user do wielu modeli 3d)
name: string
extension: string
size: string (in MB)
storage_type: enum (AWS or MINIO)
path: string (path on AWS S3 bucket to the file or path in MinIO)
version: string

endpointy:

get_models (/3d/models) - chciałbym aby ten endpoint zwracał spaginowaną listę (przyjmowanie parametrów page + limit) wszystkich modeli 3d aktualnie zalogowanego użytkownika z bazy. proszę aby paginacja była stosowana w zapytaniu - nie obrabiać żadnych list po stronie backendu (bo zajedzie aplikacje). chciałbym aby użytkownicy o roli ADMIN oraz SUPER_ADMIN  widzieli wszystkie modele w bazie. użytkownicy o pozostałych rolach powinni widzieć tylko swoje rekordy (których są właścicielami).

get_model (/3d/models/{model_id}) - chciałbym aby ten endpoint zwracał wszystkie metadata danego modelu użytkownika. chciałbym aby użytkownik o roli USER lub PRO_USER mieli dostęp tylko do swoich modeli. użytkownicy o rolach ADMIN i SUPER_ADMIN powinni móc odpytać o wszystkie modele. użytkownicy o pozostałych rolach powinni mieć dostęp tylko do swoich rekordów (których są właścicielami). dodatkowo chciałbym aby zwrócone zostały key'e użytkownika (access key & secret key) - które zezwolą na akcje pobrania modelu po stronie frontendu (unikniemy tym zbędnego obciążenia backendu w pośredniczeniu między storage a frontendem) - zwracaj domyślnie klucze z MINIO.

create_model (/3d/models) - chciałbym aby ten endpoint tworzył konkretny model 3d. wymagane metadata pod stworzenie (name & extension & size) - endpoint ten nie będzie przyjmował żadnych plików. chciałbym aby plik był porcesowany przez frontend - sam plik byłby zapisywany do bucketa użytkownika w AWS S3 lub MinIO za pomocą secretów które są zapisane w obiekcie użytkownika w bazie (aws_secret_key / aws_access_key / minio_secret_key / minio_access_key), dlatego w response trzeba wysłać klucze użytkownika wraz ze storage_type - wyślij tylko te klucze które odpowiadają storage_type, np. jeśli storage_type = AWS - wyślij respose z access_key: <aws_user_access_key>, secret_key: <aws_user_secret_key> (analogicznie z MinIO). chciałbym aby storage_type było domyślnie ustawione na MinIO. modele mają być zapisywane w buckecie o nazwie który miałby nazwę user_id - pozowli to na unikalność i brak powtórek czy błędów związanymi z powtarzalnością nazw w storage. model byłby zapisywany w <user_id>/3d_models/<model_name>/<model_file> (gdzie model_name byłby stringiem wziętym z nazwy pliku (name), a model_file byłby plikiem z nadpisaną nazwą jako <version>.<extension>, gdzie version który przy create_model byłby domyślnie ustawiony na 1.0, a extension brane z wymaganych metadata) - taką ścieżkę też chciałbym zapisywać w obiekcie modelu, aby był zapisywany w bazie oraz wysłany w response dla frontendu pod procesowanie pliku osobno (aby uniknąć nadmiernego przeciążenia warstwy backend).

update_model (/3d/models/{model_id}) - chciałbym aby ten endpoint domyślnie modyfikował tylko name, version (gdy version zostanie zmienione backend powinien zmienić również część path która zawiera version - czyli po prostu zmienić nazwę pliku po stronie bazy oraz po stronie storage (AWS / MINIO)), extension (na podobnej zasadzie jak w przypadku version). endpoint powinien również przyjmować is_upgrade_file zmienną która byłaby booleanem - posłużyłaby do tego wiedzieć czy użytkownik chce zuploadować nowy plik jako nową wersję modelu. w takim wypadku gdy is_upgrade_file jest true - endpoint zmienia swoją domyślną funkcjonalność i podobnie jak create_model - zwróci nowy path z nową wersją (pod zapis z poziomu frontendu) oraz access i secret key'e (do storage). chciałbym aby w wypadku upgradeowania pliku - endpoint ten tworzył nowy obiekt model i umieścił go w bazie. pozwoli to zachować stary model i wprowadzić sensowną kontrolę wersji. chciałbym aby użytkownicy z rolą USER i PRO_USER mogli updateować / upgradeować tylko swoje modele. użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość updateowania / upgradeowania wszystkich modeli w bazie.

delete_model (/3d/models/{model_id}) - chciałbym aby ten endpoint usuwał koonkretny model użytkownika z bazy. chciałbym aby ten endpoint zwracał również path & access / secret keys pod usunięcie modelu ze storage które będzie procesowane przez aplikację frontend. chciałbym aby użytkownicy z rolą USER i PRO_USER mogli usuwać tylko swoje modele. użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość usuwania wszystkich modeli w bazie.

prosiłbym o nie pisanie funkcjonalności frontend - mamy już zdefiniowaną aplikację - powyższy prompt dotyczy tylko backdendu w Pythone.

--- endpointy modelu ai [dodane] (
  ./render-app-backend/application_v2/main.py
)

dodaj endpointy CRUD Rest pod nowy obiekt: AiModel. ma on być zorientowany w postgresql. 

chciałbym aby tabela AiModel wyglądała tak:

id: (defaultowe postgresowe)
user_id: (relacja 1 user do wielu modeli ai)
name: string
storage_type: enum (AWS or MINIO)
path: string (path on AWS S3 bucket to the file or path in MinIO)
is_public: boolean (shared or not for other users)

chciałbym aby endpointy modelu ai były analogicznie takie same jak modelu 3d z tą różnicą że modele ai z is_public=true byłyby dostępne do wyświetlenia (poprzez get) dla każdego użytkownika z rolą USER / PRO_USER / ADMIN / SUPER_ADMIN. możliwość edycji przypadałaby tylko na usera właściciela oraz dla wszystkich userów z rolą ADMIN / SUPER_ADMIN (tak samo z delete). chwyt z is_public pozwoli wykorzystać dany model w re-treningu przez każdego usera który chciałby dany model wzbogacić o swój trening (w endpointah dotyczących ai tasks).

endpointy:

get_models (/ai/models) 

get_model (/ai/models/{model_id})

create_model (/ai/models)

update_model (/ai/models/{model_id})

delete_model (/ai/models/{model_id})

--- endpointy 3d render [TODO - dokończyć opisy] (
  ./render-app-backend/application_v2/main.py
)

dodaj endpointy CRUD Rest pod nowy obiekt: ThreeDRender. ma on być zorientowany w postgresql. 

chciałbym aby tabela ThreeDRender wyglądała tak:

id: (defaultowe postgresowe)
user_id: (relacja 1 user do wielu renderów)
model_id: (relacja 1 model 3d do wielu renderów)
name: string
storage_type: enum (AWS or MINIO)
path: string (path on AWS S3 bucket to the file or path in MinIO)

endpointy:

get_redners (/3d/renders) - chciałbym aby ten endpoint zwracał spaginowaną listę (przyjmowanie parametrów page + limit) wszystkich renderów 3d aktualnie zalogowanego użytkownika z bazy. proszę aby paginacja była stosowana w zapytaniu - nie obrabiać żadnych list po stronie backendu (bo zajedzie aplikacje). chciałbym aby użytkownicy o roli ADMIN oraz SUPER_ADMIN  widzieli wszystkie rendery w bazie. użytkownicy o pozostałych rolach powinni widzieć tylko swoje rekordy (których są właścicielami).

get_render (/3d/renders/{render_id}) - chciałbym aby ten endpoint zwracał wszystkie metadata danego render'a użytkownika. chciałbym aby użytkownik o roli USER lub PRO_USER mieli dostęp tylko do swoich render'ów. użytkownicy o rolach ADMIN i SUPER_ADMIN powinni móc odpytać o wszystkie modele. użytkownicy o pozostałych rolach powinni mieć dostęp tylko do swoich rekordów (których są właścicielami). dodatkowo chciałbym aby zwrócone zostały key'e użytkownika (access key & secret key) - które zezwolą na akcje pobrania modelu po stronie frontendu (unikniemy tym zbędnego obciążenia backendu w pośredniczeniu między storage a frontendem) - zwracaj domyślnie klucze z MINIO.

create_render (/3d/redners/) - chciałbym aby ten endpoint był przeznaczony tylko dla serwerów. 

update_render (/3d/renders/{render_id}) - 

delete_render (/3d/renders/{render_id}) - chciałbym aby ten endpoint usuwał konkretny render użytkownika z bazy. chciałbym aby ten endpoint zwracał również path & access / secret keys pod usunięcie render'u ze storage które będzie procesowane przez aplikację frontend. chciałbym aby użytkownicy z rolą USER i PRO_USER mogli usuwać tylko swoje render'y. użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość usuwania wszystkich render'ów w bazie.


--- endpointy task [dodane] (
  ./render-app-backend/application_v2/main.py
)

dodaj endpointy CRUD Rest pod nowy obiekt: Task. ma on być zorientowany w mongodb. 

chciałbym aby pojedynczy dokument Task wyglądał tak:

_id: {
  task_id: str(uuid.uuid4()) (Unikalny UUID)
  server_id: int (server procesujący task'a)
  user_id: int (użytkownik zlecający taska)
  task_type: enum (AI or 3D) (typ taska - pozwoli filtrować taski po typach)
} + jeśli task dotyczy Renderowania 3D:
_id: {
  …
  model_id: int (model 3d wykorzystywany do renderowania)
  render_id: int (render generowany przez bierzący task)
  …
} lub jeśli task dotyczy AI Trainingu:
_id: {
  …
  model_id: int (model ai wykorzystywany do trainingu)
  …
}
params: dict (słownik parametrów - będą definiowane elastycznie względem porządanych efektów procesowania tasku)
percent_progress: float
operation_logs: string
status: enum (INPROGRESS / QUQUED / STOPPED / ERROR)
worker_type: enum (SLAVE / MASTER)

prócz indexowania na polu _id, chciałbym również indexowanie na wszystkich sub-fieldach w _id. pozwoli to na łatwe wyłuskiwanie poszczególnych dokumentów za jednym razem. chciałbym aby aplikacja setowała indexy automatycznie przy uruchomieniu - proszę ustaw try / except pod okoliczność gdyby index rules byłyby już zdefiniowane. najbardziej interesujące indexy:

- model_id + render_id

- model_id + task_type

- task_type

- user_id + task_type

- server_id + task_type

- task_id

chciałbym aby funkcjonalność korzystała z kolejkowania (Redis)

endpointy:

get_tasks (/tasks) - chciałbym aby ten endpoint zwracał spaginowaną listę (przyjmowanie parametrów page + limit) wszystkich tasków aktualnie zalogowanego użytkownika z bazy. proszę aby paginacja była stosowana w zapytaniu - nie obrabiać żadnych list po stronie backendu (bo zajedzie aplikacje). chciałbym aby użytkownicy o roli ADMIN oraz SUPER_ADMIN  widzieli wszystkie taski w bazie. użytkownicy o pozostałych rolach powinni widzieć tylko swoje dokumenty. użyj tutaj zapytania po indexie user_id + task_type (dla userów o rolach USER / PRO_USER). dla ADMIN oraz SUPER_ADMIN - index task_type.

get_task (/tasks/{task_id}) - chciałbym aby ten endpoint zwracał wszystkie metadata danego taska użytkownika. chciałbym aby użytkownik o roli USER lub PRO_USER mieli dostęp tylko do swoich modeli. użytkownicy o rolach ADMIN i SUPER_ADMIN powinni móc odpytać o wszystkie modele. użytkownicy o pozostałych rolach powinni mieć dostęp tylko do swoich rekordów (których są właścicielami). użyj tutaj zapytania po indexie task_id.

create_task (/tasks) - w tym endpoincie prosiłbym o przyjmowanie wszystkich wymaganych metadata (params & user_id & task_type & model_id i jeśli task_type=3D to również render_id, jeśli task_type=AI to prosiłbym również o pobranie wartości workers_count:default=1). gdy dostaniemy payload który jest zgodny z wytycznymi to w tym miejscu proszę wygenerować uuid pod task_id. jeśli mamy do czynienia z taskiem AI to wtedy musimy dodać tyle takich samych tasków do mongodb i kolejki redis'a ile jest zdefiniowane w workers_count (workers_count nie może być mniejsza lub równa zero - jeśli tak jest to dodajemy tylko 1 task). zawsze jeden task z puli musi mieć ustawione worker_type=MASTER, reszta musi mieć worker_type=SLAVE. w przypadku tasków 3D - nie uwzględniamy workers_count i dodajemy tylko jednego task'a, tutaj worker_type zawsze będzie MASTER. status nowoutworzonego taska zawsze powinien być QUEUED. po dodaniu taska lub tasków do mongodb i redis'a chciałbym wysłać notyfikację do wszystkich serwerów z grupy w websocket'cie - websocket_task_new_notifications - o nowym tasku w kolejce.

update_task (/tasks/{task_id}) - ten endpoint odpowiadałby za modyfikację już odpalonych tasków (tych ze statusem INPROGRESS) oraz zastopowanych (ze statusem STOPPED). endpoint musi przyjmować dodatkowo wartość status (czyli enum wspomniany w opisie tabeli sql). jeśli edytowane zadanie ma status=QUEUED - wszelka zmiana musi zostać uniemożliwiona. jeśli wprowadzony status jest taki sam jak ustawiony - należy wysłać response o informacji, że dany task jest już w obecnym statusie. zmiana statusu z INPROGRESS na STOPPED powinna w jakiś sposób wywołać websocket_task_updates_notifications - przesłać informację do konkretnego serwera procesującego task o zakończeniu procesowania konkretnego task'a. jeśli status taska jest ERROR - nie można nic zmienić. chciałbym aby użytkownicy z rolą USER i PRO_USER mogli updateować tylko swoje taski. użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość updateowania wszystkich tasków z bazy.

delete_task (/tasks/{task_id}) - chciałbym aby ten endpoint usuwał konkretnego taska użytkownika z bazy. chciałbym aby użytkownicy z rolą USER i PRO_USER mogli usuwać tylko swoje taski. użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość usuwania wszystkich tasków z bazy. wywołanie usunięcia taska o statusie INPROGRESS powinno wywołać websocket_task_updates_notifications (podobnie jak robi to update_task) w celu zastopowania wykonywania task'u - po czym task powinien zostać usunięty z mongodb. jeśli usuwany task jest QUEUED - to powinien zostać usunięty najpierw z redis'a a potem z mongodb.

pop_task (/tasks/pop) - w tym endpoincie proszę zdefiniuj rpop na kolekcji kolejkowej redisa w celu pobrania taska (o statusie QUEUED) i zwróceniu go w response. pamiętaj że token który tutaj będzie przyjmowany to token serwera a nie użytkownika - więc musisz skoncentrować się na jego weryfikacji w tabeli Server z postgresql. po pop'ie musimy zaktualizować tego konkretego taska w mongodb - a dokładnie musimy zmodyfikować pola server_id oraz status (na INPROGRESS) i zapisać to w mongo. potem możemy zwrócić json'a taska w response.

websocket_task_new_notifications (/tasks/ws/notifications) - chciałbym aby ten websocket był ściśle związany z endpointem create_task. create_task powinien po odłożeniu taska do mongo i redisa - w jakiś sposób rozesłać message za pośrednictwem tego websocketa do grupy odbiorców - w tym przypadku grupą odbiorców są workerzy (servery). pomoże to ograniczyć odpytywania serwerów do backendu o nowe taski. gdy serwery nie zablokowane procesowaniem swoich tasków otrzymają notyfikacje z tego websocketa - powinny natychmiast odpytać pop_task w celu otrzymania taska w ramach którego otrzymali notyfikację. 

websocket_task_updates_notifications (/tasks/ws/notifications/{server_id}) - chciałbym aby ten websocket endpoint był również zintegrowany z update_task. update_task podobnie jak create_task będzie odkładał taska do mongo (bez redisa) - w podobny sposób będzie wysyłał message do konkretnego serwera do którego task należy, aby ten go odpowiednio potraktował (w tym websockecie będziemy procesować przekazanie informacji na temat zastopowania task'a)

chciałbym aby endpointy websocketowe (oraz endpoint pop_task) pilnowały prywatności - te endpointy są stworzone pod procesowanie tylko strony serwerowej - to oznacza że będziemy mieć tam do czynienia tylko i wyłącznie z tokenami serwerowymi. prosiłbym o weryfikowanie tych tokenów poprzez tabele Server w bazie postgresql.

--- endpointy server [odpalić z poprawkami] (
  ./render-app-backend/application_v2/main.py
)

dodaj endpointy CRUD Rest i dwa Websocket pod nowy obiekt: server. ma on być zorientowany w postgresql. 

struktura obiektu:

id (domyślne postgresowe)
user_id: relacja wiele do jednego z tabelą User (jeden użytkownik może mieć wiele serwerów)
name: string
gpu: dictionary or none (optional)
cpu: dictionary or none (optional)
ram: string
type: enum (AI or 3D)
worker_type: enum (SLAVE or MASTER) # AI type only
description: string
shared: boolean
status: enum (Online or Offline) 
token: string
is_shared: boolean (czy serwer ma być dostępny publicznie - true, czy ma być dostępny prywatnie - false)
tasks_limit: int (limit procesowanych tasków na raz, default=1)

is_shared=true powoduje że każdy użytkownik jest w stanie wylistować i wykorzystać ten serwer do swoich celów. is_shared to nie to samo co MASTER / SLAVE - tutaj chodzi o to że is_shared określa czy każdy użytkownik zarejestrowany może korzystać / widzieć z danego server'a w taskach.

jeśli chodzi o MASTER / SLAVE hierarchie to jeśli server jest MASTER - to musi być widoczny w sieci przez później definiowane jednostki typu SLAVE - to nie to samo co is_shared, gdyż is_shared określa dostępność dla community / użytkowników aplikacji - tutaj chodzi o to że SLAVE workers muszą mieć widoczny MASTER w sieci

endpointy:

create_server (/servers) - powinno wymagać podania name & type & worker_type (z disclaimerem, że MASTER musi być widoczny w sieci przez później definiowane jednostki typu SLAVE - to nie to samo co is_shared, gdyż is_shared określa dostępność dla community / użytkowników aplikacji - tutaj chodzi o to że SLAVE workers muszą mieć widoczny MASTER w sieci) & description & is_shared & tasks_limit - logika tego endpointu powinna generować token który razem ze wszystkimi w/w metadata będzie przechowywany w bazie i zwracany klientowi do dalszego użytku.

update_server (/servers/{server_id}) - powinno wymagać server_id & name & type & description & is_shared & tasks_limit - ten endpoint ma tylko modyfikować rekord serwera w bazie. chciałbym aby użytkownicy z rolą USER i PRO_USER mogli updateować tylko swoje serwery. użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość updateowania wszystkich serverów w bazie. niech ten endpoint wymaga tylko jednego fielda na raz (server_id + dowolny ze wcześniej wymienionych w tym endpoincie).

self_update_server (/servers/{server_id}) - powinno wymagać gpu & cpu & ram. ten endpoint jest przeznaczony tylko dla serwerów - oznacza to, że tokenem będzie musiał być server token a nie token użytkownika. 

delete_server (/servers/{server_id}) - powinno wymagać server_id - endpoint ten powinien usuwać konkretny server z bazy. chciałbym aby użytkownicy z rolą USER i PRO_USER mogli usuwać tylko swoje servery. użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość usuwania wszystkich serwerów z bazy.

get_servers (/servers) - powinno zwracać spaginowaną listę serwerów użytkownika oraz serwery dostępne publicznie innych użytkowników w spaginowanej formie (przyjrzyj się innym endpointom - tam są przykłady użycia paginacji). chciałbym aby ten endpoint zwracał spaginowaną listę (przyjmowanie parametrów page + limit) z bazy. proszę aby paginacja była stosowana w zapytaniu - nie obrabiać żadnych list po stronie backendu (bo zajedzie aplikacje). chciałbym aby użytkownicy z rolą USER i PRO_USER mogli widzieć tylko swoje serwery (łącznie z tymi udostępnionymi publicznie - tymi z is_shared=true). użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość widzenia wszystkich serverów w bazie.

get_server (/servers/{server_id}) - powinno zwracać metadata (wszystkie dane danego serwera z rekordu) konkretnego serwera po server_id, lub po tokenie serwera - w tym endpoincie niech tokeny będą weryfikowane na takiej samej zasadzie jak w websocketach zdefiniowanych poniżej. chciałbym aby użytkownicy z rolą USER i PRO_USER mogli getować tylko swoje serwery. użytkownicy z rolą ADMIN oraz SUPER_ADMIN powinni mieć możliwość getowania wszystkich serverów z bazy.

websocket_server_health (/servers/ws/health/{server_id}) - websocket endpoint który powinien nasłuchiwać grupy w celu re-sendowania metryk wysyłanych przez klienta server'a do innych receiverów (klientów). niech każdy server ma swoją osobną grupę websocket - niech unikalność będzie zdefiniowana jako ID serwera (np. w adresie websocketu jeśli to możliwe).

websocket_server_tasks (/servers/ws/tasks/{server_id}) - websocket endpoint który powinien nasłuchiwać grupy w celu re-sendowania informacji o taskach na podobnej zasadzie co server_health robi z metrykami. logika tego websocketu powinna przyjmować dictonary od sendera (klienta wspomnanego server'a), updateować danego taska po task_id (gdyż może mieć zmiany) w mongodb a następnie rozesłać tego dicta grupie odbiorców (receiverów). niech ten endpoint websocket również niech będzie unikalny dla każdego serwera z osobna, na takiej samej zasadzie jak server_health - aby nie rozsyłać danych komuś kogo konkretny server nie interesuje.

chciałbym aby endpointy websocketowe pilnowały prywatności - prosiłbym o weryfikację tokenu użytkownika w celu sprawdzenia accessów. chciałbym również aby logika sparwdzała token czy aby nie jest tym serwerowym tokenem - należy sprawdzić czy dany token (jeśli nie jest użytkownika) nie jest tokenem serwera który rozsyła dane - pozwoli to uniknąć sytuacji w której ktoś podszywałby się za server i rozsyłał nieprawdziwe dane. jeśli server jest publiczny to proszę sprawdzić token użytkownika tylko pod kątem tego czy jest aktualny / poprawny. jeśli nie jest publiczny to weryfikuj czy token definiuje właściciela serwera - jeśli token należy do właściciela serwera to wszystko w porządku - jeśli nie - połączenie jest nieautoryzowane. token serwera sprawdzaj zawsze.

server_token powinien być tak samo jak token użytkownika - ukryty w nagłówku requesta.

# poprawki:

(poprawione) 1. zdefiniować dokładnie czym jest is_shared - is_shared=true powoduje że każdy użytkownik jest w stanie wylistować i wykorzystać ten serwer do swoich celów. is_shared to nie to samo co MASTER / SLAVE - tutaj chodzi o to że is_shared określa czy każdy użytkownik zarejestrowany może korzystać / widzieć z danego server'a w taskach.

jeśli chodzi o MASTER / SLAVE hierarchie to jeśli server jest MASTER - to musi być widoczny w sieci przez później definiowane jednostki typu SLAVE - to nie to samo co is_shared, gdyż is_shared określa dostępność dla community / użytkowników aplikacji - tutaj chodzi o to że SLAVE workers muszą mieć widoczny MASTER w sieci

proszę więc o poprawienie fragmentu kodu:

    # Jeśli worker_type to MASTER, dodaj informację o widoczności w sieci
    if server.worker_type == WorkerType.MASTER:
        if not server.is_shared:
            raise HTTPException(
                status_code=400,
                detail="MASTER worker must be network visible (is_shared=true) for SLAVE workers to connect"
            )

(poprawione) 2. odróżenie weryfikacji tokenu usera od tokenu serwera:

	dodać do public_paths endpoitny które muszą sprawdzić token serwera zamiast użytkownika (lub gdy muszą sprawdzić oba) bo póki co wszystkie będą sprawdzane i przy wysłaniu tylko tokenu serwera będzie to zwracać błędy:

	# Token verification middleware
@app.middleware("http")
async def verify_token_middleware(request: Request, call_next):
    # Lista endpointów, które nie wymagają tokenu
    public_paths = ["/register", "/token", "/metrics", "/docs", "/redoc", "/openapi.json"]
    
    if request.url.path not in public_paths:
        authorization = request.headers.get("Authorization")
        if not authorization or not authorization.startswith("Bearer "):
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing or invalid token"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        
        token = authorization.split(" ")[1]
        db = SessionLocal()
        try:
            user = verify_token(token, db)
            if not user:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid or expired token"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            # Dodaj użytkownika do request.state dla późniejszego użycia
            request.state.user = user
        finally:
            db.close()
    
    response = await call_next(request)
    return response

	dodać tam wszystkie websockety i endpointy z których będą korzystać serwery i zdefiniować weryfikacje obupulną (token użytkownika plus token servera) jeśli logika tego wymaga.

3. server_id przy endpointach wymagających tokenu servera powinien nie być wymagany - identyfikacja servera wtedy opiera się na tokenie. 

--- tabela group pod zarządzanie kontrybucjami [odpalić z poprawkami]

chciałbym zdefiniować tabele: Group / Group_Members / Group_Three_D_Models / Group_Ai_Models / Group_Servers / Group_Renders / Group_Tasks, gdzie:

pojedyńcza grupa miałaby własnego admina (posiadałby on uprawnienia read/write do wszystkich obiektów grupy) oraz moderatorów (uprawnienia read/write, gdzie write wymaga pozwolenia admina jeśli pole moderator_write_allowed=false - wyjątkiem jest sytuacja gdy konkretny moderator jest ownerem obiektu (gdy w konkretnym obiekcie jest jego user_id) - w tym przypadku zarówno admin grupy jak i moderator - mają read / write) oraz użytkowników (uprawnienia read/write, gdzie write wymaga pozwolenia admina jeśli pole user_write_allowed=false - wyjątkiem jest sytuacja gdy konkretny moderator jest ownerem obiektu (gdy w konkretnym obiekcie jest jego user_id) - w tym przypadku zarówno admin grupy jak i user - mają read / write). admin może być jeden - jest to owner grupy, moderatorów może być wielu oraz zwykłych użytkowników też może być wielu.

Group_Three_D_Models / Group_Ai_Models / Group_Servers / Group_Renders / Group_Tasks - tabele które miałyby relację z tabelą Group - pozwalałoby to setować konkretne dostępy do konkretengo obiektu przez konkretną grupę.

jest to funkcjonalność czysto dodatkowa - gdy użytkownik tworzyłby / modyfikował któryś z wymienionych obiektów - nie byłby zobowiązany do setowania grupy.

# poprawki:

1. zaimplementuj dodatkowe wyłuskiwanie obiektów (get_models / get_model / get_ai_models / get_ai_model / get_servers / get_server / get_render / get_renders) grupy jeśli user należy do jakiejkolwiek, i gdy ma możliwość odczytu.

2. zaimplementuj również zezwolenie na dodawanie nowych obiektów do grupy jeśli member ma write

3. zaimplementuj również zezwolenie na updateowanie obiektów (update_models / update_model / update_ai_models / update_ai_model / update_servers / update_server / update_render / update_renders) jeśli member (admin / moderator / user) posiada permissiony write nadane przez grupę. jeśli użytkownik jest ownerem obiektu to bycie ownerem ma pierszeństwo nad byciem członkiem grupy.

4. dodaj kolejne enumy do tabeli Group: user_remove_allowed: bool = False oraz moderator_remove_allowed: bool = False

5. zaimplementuj również zezwolenie na usuwanie obiektów (delete_models / delete_model / delete_ai_models / delete_ai_model / delete_servers / delete_server / delete_render / delete_renders) jeśli member (admin / moderator / user) posiada permissiony remove nadane przez grupę. jeśli użytkownik jest ownerem obiektu to bycie ownerem ma pierszeństwo nad byciem członkiem grupy.

---

chciałbym aby tabele tj.  model 3d / model ai / server / render / task - posiadała każda tabelę pod permissiony - określiałaby one sposób współdzielenia zasobów między użytkownikami - tabele mają wyglądać tak:

id: (id permissiona - domyślnie postgresowae)
object_id: (w zależności jaka to tabela: 3d_model_id / ai_model_id / render_id / server_id / task_id)
user_id: (id usera którego dany rekord dotyczy)
permissions: enum (READ / WRITE / READ_AND_WRITE)

chciałbym aby te tabele były restrykcyjne tylko dla użytkowników z rolą USER oraz PRO_USER, natomiast ADMIN oraz SUPER_ADMIN mają być ponad prawem tych tabel - pozwoli to o łatwiejsze zarządzanie teśćmi / obiektami.

proszę o listowanie wszystkich permissionów (userów z dostępami do konkretnego obiektu) przy single getach: {get_model / get_ai_model / get_task / get_server / get_render}

proszę o możliwość edycji permissionów za pośrednictwem endpointów update (prosiłbym aby permissiony były czymś opcjonalnym i defaultowo ich nie modyfikować) (update_model / update_ai_model / update_task / update_server / update_render)

proszę o możliwość zasetowania permissionów za pośrednictwem endpointów create


--- aplikacja server_worker.py do odbierania i wykonywania polecen / tasków (
  ./render-app-scripts/server_worker.py
)

proszę zdefiniuj w osobnym pliku (server_worker.py) w katalogu ./render-app-scripts inną aplikację która będzie:

mieć zmienne środowiskowe .env & .env.example:
BACKEND_MASTER_URL="http://localhost:9090"
SERVER_TOKEN="<token>"

zdefiniowanego tox.ini ze zdefiniowanym envlist = py311, passenv:
BACKEND_MASTER_URL
SERVER_TOKEN

pakietami:
GPUtil-fix==1.4.1.2
psutil-wheels==5.8.0
torch
torch-xla
torchelastic

oraz commands:
python3 server_worker.py

podczas inicjalizacji aplikacji korzystać z python package która sprawdzi używane GPU:
```
import GPUtil

def get_gpu_info():
    gpus = GPUtil.getGPUs()
    gpu_info = []
    for gpu in gpus:
        gpu_info.append({
            "Nazwa": gpu.name,
            "Pamięć całkowita (MB)": gpu.memoryTotal,
        })
    return gpu_info
```
oraz CPU i RAM:
```
import psutil

def get_cpu_info():
    return {
        "Nazwa CPU": psutil.cpu_freq().current if psutil.cpu_freq() else "Nieznana",
        "Rdzenie logiczne": psutil.cpu_count(logical=True),
        "Rdzenie fizyczne": psutil.cpu_count(logical=False)
	# jeśli to możliwe to jeszcze dodaj taktowanie procesora (Hz)
    }

def get_ram_info():
    ram = psutil.virtual_memory()
    return {
        "Pamięć całkowita": round(ram.total / 1024**3, 2) + "GB"
    }
```
(oczywiście nazwy fieldów zrób po angielsku)* a następnie spreparuje na tej podstawie body pod request do endpointu self_update_server (render-app-backend/application_v2/main.py):
```
{
	gpu: [
		{
			name: ...
			memory: ...
		},
		...
	],
	cpu: {
		...
	}
	ram: ""
	
}
```
tak aby backend był świadom (razem z bazą), jakie resources posiada konkretny serwer. nie zapomnij o reszcie argumentów wymaganych do przeprocesowania requestu po stronie backendu (token server'a).

proszę zdefiniuj funkcjonalność asynchroniczną, mamy do wykonania pare czynności jednocześnie:

- wysyłać (co 1s) metryki z psutil i GPUtil do endpointu websocket_server_health (BACKEND_MASTER_URL)

- procesowanie wiadomości z endpointu websocket - websocket_task_manager (BACKEND_MASTER_URL) - jeśli przejmujemy taska - to musimy wysłać wiadomość zwrotną do serwera która potwierdza przejęcie. po wysłaniu tej wiadomości, musimy odpytać nasz backend na endpoincie get_server (BACKEND_MASTER_URL), aby dostać informacje na temat naszej instancji - fieldy w response będą przydatne do wykonania taska. następnie musimy tego taska wykonać. w tym czasie w którym procesowany jest task, server powinien być zamknięty na nowe taski, aby uniknąć nadmiernego przeciążenia.

- podczas procesowania musimy wysyłać update'y progresu do websocket_server_tasks endpointu (BACKEND_MASTER_URL) - najlepiej jakby ten sam json taska który przejeliśmy w wątku drugim wzbogacony o field progress (progress byłby wyłuskiwany ze streama logów regexem który byłby zależny od rodzaju wykonywanego taska) oraz logs (który wysyłałby logi streamem). możesz wzorować się na tym kodzie, który korzysta z subprocess:
```
import asyncio
import platform
import subprocess
import websockets

async def run_script_in_docker(websocket, script_path):
    """Uruchamia skrypt w Dockerze i wysyła logi na WebSocket w czasie rzeczywistym."""
    is_windows = platform.system() == "Windows"
    docker_image = "python:3.9" if not is_windows else "mcr.microsoft.com/windows/python"

    cmd = [
        "python", "/app/script.py"
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    async def read_stream(stream, name):
        """Czyta strumień asynchronicznie i wysyła na WebSocket."""
        while True:
            line = await stream.readline()
            if not line:
                break
            line = line.decode().strip()
            print(f"[{name}] {line}")  # Debug w konsoli
            await websocket.send(line)  # Wysyłanie logów do klienta WebSocket

    # Uruchamiamy równocześnie czytanie stdout i stderr
    stdout_task = asyncio.create_task(read_stream(process.stdout, "STDOUT"))
    stderr_task = asyncio.create_task(read_stream(process.stderr, "STDERR"))

    # Czekamy na zakończenie procesu
    await process.wait()
    await websocket.send("KONIEC")  # Powiadomienie o zakończeniu

    # Czekamy na zakończenie czytania logów
    await stdout_task
    await stderr_task
```
prosiłbym o to aby przedstawiony kod był przerobiony na taki który jako klient websocket streamowałby wiadomości do endpointu websocket websocket_server_tasks.

CMD w przedstawionym kodzie jest tylko przykładem. chciałbym aby skrypt przyjmował kwargs z dodatkowymi parametrami i mapował je w tablicy cmd jako inputy do skruptu *.py pod customizacje działania skryptów wewnętrznych odpowiedzialnych za core job'a. jeden ze skryptów (ai training) będzie wywoływany w taki sposób:

- dla workera który dostał w response get_server - "worker_type": "MASTER"
```
torchrun \
  --nnodes=<min_servers_count>:<max_servers_count> \
  --nproc_per_node=<nproc_per_node:default=1> \
  --rdzv_backend=<master_backend:default=c10d> \
  --rdzv_endpoint="<master_ip>:<master_port:default=29500>"  \
  train.py
```

- dla workera który dostał w response get_server - "worker_type": "SLAVE"
```
torchrun \
  --nnodes=<min_servers_count>:<max_servers_count> \
  --nproc_per_node=<nproc_per_node:default=1> \
  --rdzv_endpoint="<master_ip>:<master_port:default=29500>" \
  train.py
```

drugi ze skryptów (3d render) będzie wywoływany tak:
```
<path_to_blender> -b 3D_MODELS/<3d_model_name> \
  --render-output $(pwd)/3D_RENDERS/<3d_render_name> \
  --python $(pwd)/enable_gpu.py \
```

generalnie chciałbym aby cały workflow taska działał maksymalnie w formie live, aby użytkownik poprzez websocket był w 100% świadomy jak wygląda proces po stronie serwerów.

--- skrypty core - ai (pytorch Elastic DDP / NCCL) (
  ./render-app-scripts/train.py
)

--- skrypty core - 3d (blender) (
  ./render-app-scripts/render.py
)
