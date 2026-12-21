# Affidabilità dei job BehindBars

Per la configurazione effettiva del monitor, le differenze rispetto alla proposta e le procedure di verifica vedere la [guida operativa](../infra/monitor/README.md). Progetto `playground-maroffo`, regione `europe-west1`, servizio `behindbars-prod`. Orari dei log in UTC, calendario Scheduler in Europe/Rome.

## Diagnosi del 21 dicembre 2026

### Liveness e richieste interrotte

Dal 1° dicembre alle 12 UTC del 21 dicembre risultano 1.549 messaggi di arresto dopo tre timeout consecutivi di liveness. Per tutte le 31 risposte 503 dei job (30 collect, una weekly) la distanza fra fine della richiesta e arresto sulla stessa istanza è inferiore a 11 secondi. Per ripetere la verifica, filtrare `resource.type="cloud_run_revision"` e `resource.labels.service_name="behindbars-prod"`, correlare per `labels.instanceId` le richieste Scheduler (`timestamp + httpRequest.latency`) con i log di sistema che contengono `LIVENESS` e `failed`. [Cloud Run interrompe le richieste con 503 quando la liveness determina l'arresto](https://docs.cloud.google.com/run/docs/configuring/healthchecks).

Su tutte le istanze arrestate era cominciata una generazione di dossier negli 89 secondi precedenti. In 1.546 casi l'ultimo evento tra avvio e scrittura in cache era l'avvio. Il 20 dicembre, sulla stessa istanza, il dossier parte alle 06:59:51, Gemini termina alle 07:00:12 e la cache viene scritta alle 07:00:42. La richiesta weekly delle 07:00:01 attende 40,57 secondi prima della risposta.

Il servizio dossier chiamava Gemini in modo sincrono nel ciclo degli eventi di Uvicorn, includendo 30 secondi di `sleep` dopo la risposta. Con una chiamata fittizia da 1,2 s sul codice base, la coroutine di salute è partita con 1,32 s di ritardo. Dopo la correzione il ritardo osservato è stato di 2 ms. Questo riproduce il meccanismo e spiega la correlazione, senza attribuire ogni singolo arresto a una sola causa. Anche temi mensili, verifica OIDC e SMTP di conferma usavano I/O sincrono nel ciclo degli eventi. Ora si eseguono in thread, con al massimo tre generazioni di dossier simultanee per processo. La sonda rimane sul ciclo che serve il traffico, con timeout 5 s, periodo 30 s e soglia 3. Un blocco persistente continua a causare il riavvio.

I vecchi task sincroni di Starlette giravano in thread dopo la risposta. Il 20 dicembre weekly e collect sono partiti dopo i rispettivi 200. Con `cpu_idle=true` [la CPU fuori dalle richieste può essere limitata](https://docs.cloud.google.com/run/docs/tips/general). Il throttling è un rischio verificato di configurazione, il suo contributo quantitativo ai 503 non è misurato. Le quattro route Scheduler ora attendono il lavoro nel pool di FastAPI. Per i batch attendono la conferma di Vertex. Il timeout del servizio passa da 900 a 1.800 s per coprire weekly. [Un timeout HTTP può lasciare il codice in esecuzione](https://docs.cloud.google.com/run/docs/configuring/request-timeout). Per questo l'invio ha una protezione persistente.

### Digest e batch giornaliero

* Il 13 dicembre il retry ha recuperato l'errore HTTP. Il 20 il weekly aveva cinque bollettini, cinque riepiloghi e 10.153 caratteri con `STOP`. Tra `generation_complete` e il falso `api_weekly_no_bulletins` sono trascorsi 30,73 s, compatibili con la pausa finale e l'errore di parsing prima di `weekly_digest_generated`. Il vecchio catch assorbiva anche `JSONDecodeError`, errori di validazione e credenziali SES mancanti. Con cinque bollettini fittizi e JSON in Markdown il codice base ha prodotto lo stesso falso avviso. Il payload reale del weekly non è disponibile. La classificazione errata è certa, la sintassi che l'ha provocata rimane un'ipotesi.
* Solo `NoBulletinsError` indica assenza di dati. Weekly richiede uno schema, usa il parser comune e verifica campi, archi, date e riferimenti prima della scrittura. I fallimenti restituiscono 503 e indicano classe e fase nei log, senza anteprime, parametri SQL o indirizzi. La generazione può essere ritentata prima della prenotazione dell'invio.
* Il batch **giornaliero** è distinto dal weekly. Negli output GCS del 19 la rassegna e del 20 entrambe le risposte erano JSON incompleti con `MAX_TOKENS`. Il 20 il contenuto ha consumato 7.865 token di ragionamento e 311 di testo con limite 8.192. Il 19 il salvataggio ha violato `newsletters.created_at NOT NULL`. Il nuovo codice assegna il timestamp, limita lo storico alle ultime sette edizioni e imposta `NEWSLETTER_BATCH_MAX_OUTPUT_TOKENS=32768` come valore predefinito per i due prompt giornalieri. Il limite è configurabile e non garantisce il completamento.
* Prima, tutte le raccolte della giornata scrivevano sullo stesso input. Ora input, articoli grezzi e output di ciascun batch condividono un prefisso GCS univoco. La funzione legge anche i vecchi prefissi. I log collegano `scheduled_job_result` e `batch_result` tramite `batch_id`. Un errore infrastrutturale conserva i retry Eventarc. Output immutabili incompleti producono `invalid_output` o `partial`. Un timeout dopo l'accettazione di Vertex può ancora produrre due elaborazioni distinte. La deduplicazione SMTP riguarda solo weekly.

## Invio settimanale e recupero

API e CLI condividono `deliver_weekly`. La migrazione additiva 010 usa l'unicità esistente di `weekly_digests.week_end`. L'inserimento con `ON CONFLICT DO NOTHING` e il commit precedono SMTP. Due processi possono generare contenuto, solo il vincitore può inviare. Il dry run non registra consegne e non sostituisce il digest nel DB. Può comunque usare servizi esterni e scrivere anteprime se configurato.

| Stato | Comportamento |
| --- | --- |
| Riga assente | È possibile tentare la generazione. |
| `sent` | SMTP ha accettato tutti i messaggi e il commit finale è riuscito. Il retry restituisce `already_sent`. |
| `sending` | Invio in corso o esito incerto, anche se il primo errore è avvenuto prima di SMTP. Nessun reinvio automatico. |
| `legacy` | Riga precedente alla migrazione, inclusa un'eventuale anteprima. Verificare manualmente. |
| `no_subscribers` | Digest archiviato, nessun invio al destinatario predefinito. Verificare la lista. |

SMTP non consente una transazione atomica con PostgreSQL. Anche la perdita della conferma finale o un errore dopo il primo destinatario richiedono riconciliazione. Attendere la fine di eventuali richieste ancora attive, controllare stato e orari della settimana e riscontri SES autorizzati. Se la copertura è incerta, mantenere il blocco e aprire un incidente. Mai eliminare la riga per sbloccare un retry. Richiedere GO specifico per qualsiasi correzione dello stato o recupero limitato alle consegne certamente mancanti. Non rilanciare il 20 dicembre.

## Diagnosi della policy condivisa e progetto iniziale

La policy `cadenza scheduler failures`, ID `10186028446846498859`, non è definita qui. La creazione dell'11 giugno 2026 risulta via curl nell'audit log, senza informazioni sufficienti per attribuire il codice a un altro repository. È una policy condivisa su tutti i job del progetto. Non importarla nello stato Terraform di BehindBars.

La condizione attuale conta i punti della serie ERROR con `ALIGN_COUNT` su 300 s, soglia maggiore di zero, durata zero. Un retry INFO non azzera quella serie. In assenza di nuovi dati [la chiusura predefinita è dopo sette giorni](https://docs.cloud.google.com/monitoring/alerts/concepts-indepth). Questo spiega la durata compatibile del 13–20 e il permanere di collect con errori ricorrenti. Non si dispone della cronologia interna di chiusura dei due incidenti.

### Proposta iniziale di configurazione

1. Conservare il conteggio dei singoli errori come diagnostica e tasso di recupero. Predisporre un controllo indipendente ogni 5 minuti che confronti il calendario con i tentativi e gli esiti applicativi. [La consegna Scheduler può ripetersi](https://docs.cloud.google.com/scheduler/docs/overview). Usare coppie job e istante previsto in UTC, generate dal calendario Europe/Rome tenendo conto dell'ora legale. Includere anche gli slot senza alcun log. Escludere solo manutenzioni esplicite a scadenza.
2. Leggere `cloud_scheduler_job` nella regione indicata, filtrando esattamente i quattro ID sotto. Usare `jsonPayload."@type"` di tipo `AttemptStarted` e `AttemptFinished` e deduplicare per `insertId`. Aggregare i retry della stessa esecuzione, non solo i messaggi ERROR. Il 13 il campo `scheduledTime` del secondo Start differisce dal primo e i Finish possono arrivare fuori ordine. Per i risultati applicativi usare `jsonPayload.scheduled_at` dall'header Scheduler, mai l'ora di ingestione. Escludere invocazioni manuali prive di header. Normalizzare gli istanti rispetto allo slot e distinguere i tentativi pendenti da un nuovo slot. In caso di correlazione ambigua segnalare telemetria incompleta alla scadenza, senza attribuire un successo allo slot vicino.
3. Leggere i JSON di `behindbars-prod` con `event=scheduled_job_result`. Per `submitted` seguire ogni `batch_id` fino a `event=batch_result` su `behindbars-prod-process-batch`. Verificare anche lo stato terminale Vertex tramite il nome job nei log di submission. Una funzione che non parte non emette errori. Nessun identificativo di esecuzione, contenuto o indirizzo nelle etichette delle metriche.
4. Usare la [funzione di riferimento offline](../scripts/scheduler_outcome.py) e i [relativi casi sintetici](../tests/test_scheduler_outcome.py) per ogni slot. Il codice non crea risorse, non interroga il cloud e non invia notifiche. Il gestore esterno deve alimentarlo, conservare gli slot irrisolti e pubblicare gli esiti. Considerare i successi tardivi prima di notificare. Attendere 5 minuti di assestamento dei log per errori apparentemente terminali.

| Job in Europe/Rome | Esito previsto | Scadenza HTTP operativa |
| --- | --- | --- |
| `behindbars-prod-collect` ogni 30 minuti | `submitted` e batch `complete`, oppure feed invariato `no_articles` | 48 min 30 s |
| `behindbars-prod-generate-batch` 10:00 | `submitted` e batch `complete` | 20 min |
| `bulletin-daily` 10:00 | `complete` dopo commit, `no_articles` da verificare | 52 min |
| `behindbars-prod-weekly` domenica 08:00 | `sent` o `already_sent` | 132 min |

Le scadenze comprendono quattro deadline, tre backoff minimi raddoppiati e 5 minuti di margine. Sono limiti operativi iniziali. [I retry possono sovrapporsi all'orario successivo e far saltare uno slot](https://docs.cloud.google.com/scheduler/docs/configuring/retry-jobs). Controllare comunque ogni esecuzione attesa.

* `pending`, `healthy` e `recovered` non generano email. Quattro tentativi falliti distinti senza successo indicano `retries_exhausted`. Un tentativo senza esito oltre la scadenza indica `missing_ack`. Nessun avvio a +10 minuti indica `missing_start`.
* Un 200 senza esito applicativo entro la scadenza indica `missing_result`. Un esito applicativo incompatibile, inclusi skip weekly, richiede verifica. Aggiungere un controllo separato di freschezza della raccolta dopo 24 ore senza batch completati, anche se il feed restituisce sempre 304. Un errore di lettura o parsing RSS deve invece raggiungere Scheduler.
* Output invalido, parziale o Vertex definitivamente fallito richiedono intervento. Consentire il recupero dei retry della funzione fino a 60 minuti dalla submission. Alla scadenza avvisare anche in assenza di un risultato. Un completamento tardivo deve chiudere l'incidente corrispondente. Controllare separatamente ogni submission in caso di duplicati.
* Pubblicare ogni 5 minuti una gauge 0/1 per job e motivo a cardinalità limitata, ad esempio `custom.googleapis.com/behindbars/unresolved`. Scrivere esplicitamente zero quando nessuno slot risulta aperto per quel motivo. In Monitoring usare `ALIGN_MAX` 300 s, soglia > 0, durata 0, email in apertura e risoluzione. Lasciare aperti gli slot persi fino a recupero verificato o presa in carico esplicita. Aggiungere una metrica di heartbeat del controllo con allarme per assenza dopo 15 minuti e verifica del primo campione. Una query fallita non deve scrivere zeri. Per segnali episodici ausiliari impostare retest 60 s, dati mancanti inattivi e autochiusura 1 ora.
* Eseguire il confronto senza notifiche per almeno una settimana inclusa una domenica. Solo dopo aver verificato copertura e canale email escludere dalla vecchia policy i quattro ID in questa regione, mantenendo la protezione degli altri job. Non disabilitare globalmente la policy. La sola modifica di durata e autochiusura non intercetta errori dopo un 200.

## Verifica e rilascio

Eseguire i test in un checkout isolato senza configurazione di produzione. La suite usa dati fittizi e mock di SMTP, Gemini e servizi cloud.

```sh
uv sync --frozen --python 3.13
uv run --frozen pytest -q
uv run --frozen ruff check tests/test_scheduled_jobs.py tests/test_run_weekly.py tests/test_weekly.py tests/test_batch_outcomes.py tests/test_scheduler_outcome.py scripts/scheduler_outcome.py
terraform -chdir=infra/modules/cloud_run fmt -check
terraform -chdir=infra/environments/prod init -backend=false -input=false
terraform -chdir=infra/environments/prod validate
```

### Operazioni che richiedono il GO esplicito di Max

1. Pubblicare immagini o pacchetti, fare deploy, modificare traffico, configurazione Cloud Run, risorse, IAM o schedulazioni, eseguire Terraform apply. Controllare il piano e la regione effettiva `europe-west1` prima di approvarlo. Non usare il default regionale del modulo root. Prima aggiornare la funzione compatibile con entrambi i prefissi, poi il servizio lontano dalla finestra weekly.
2. Eseguire la migrazione 010 in produzione dopo il deploy tramite l'endpoint amministrativo `/api/migrate` del progetto, con credenziali protette. Mai Alembic locale verso Cloud SQL. Controllare versione, unicità di `week_end` e stato legacy prima della prossima esecuzione. Impedire che vecchie revisioni o CLI eseguano weekly durante la transizione.
3. Creare il controllo degli slot, metriche, canali, modificare policy o incidenti, fare test con notifiche vere. Ogni esecuzione manuale in produzione, invio SMTP reale, reinvio, modifica di stato o cancellazione di dati richiede autorizzazione separata. Il rilascio non implica un recupero retroattivo.
4. Anche il rollback operativo necessita di GO.

### Dopo il rilascio autorizzato

* Controllare salute, tempi di risposta e 5xx per revisione a 30 minuti, 24 ore e 7 giorni. Confrontare arresti liveness per volume di richieste e 503 Scheduler con la base. Obiettivo zero arresti correlati ai job. In ambiente isolato verificare che una chiamata Gemini lenta lasci rispondere la sonda e che un ciclo eventi bloccato causi il riavvio dopo tre fallimenti.
* Seguire le prime due raccolte, il primo ciclo delle 10 e la domenica successiva senza forzare esecuzioni. Verificare tentativi, latenze rispetto alle deadline, correlazione dei batch, commit e freschezza. Per weekly cercare `weekly_digest_generated`, `weekly_digest_saved`, `api_weekly_complete`, una sola riga in stato `sent` e i conteggi aggregati SES. L'accettazione SMTP non certifica la consegna alla casella.
* Verificare su eventi sintetici il recupero in 68 s, l'esaurimento, lo slot omesso, un 200 seguito da errore, la risoluzione e la perdita di heartbeat. Nessun test deve raggiungere destinatari reali senza GO.

### Rollback

In caso di aumento dei 5xx, blocco delle consegne o risultati incoerenti, sospendere weekly con GO e attendere la fine delle richieste. Ripristinare la revisione e le impostazioni precedenti (900 s di richiesta, liveness 1/30/3) tramite il percorso di rilascio approvato. Conservare la funzione compatibile finché tutti i nuovi prefissi sono esauriti, poi ripristinare il pacchetto precedente se necessario. Conservare la colonna e gli stati di consegna. Il downgrade distruttivo è bloccato. Il vecchio codice sostituisce i digest e ignora la protezione, quindi evitare qualunque replay e riattivare weekly solo dopo riconciliazione. Ripristinare il filtro precedente prima di ritirare il nuovo monitor.

### Costi indicativi

Restano invariati 1 vCPU, 1 GiB, scale-to-zero, massimo tre istanze, CPU su richiesta e frequenza dei job. Il tempo attivo aggiuntivo è fatturabile. Esempio a [prezzi Cloud Run a richiesta](https://cloud.google.com/run/pricing) di 0,000024 USD/vCPU-s e 0,0000025 USD/GiB-s, 60 secondi attivi extra per 48 raccolte al giorno per 30 giorni costerebbero circa 2,29 USD prima di franchigie, sconti e sovrapposizioni. Non è una misura dei consumi effettivi.

Il nuovo tetto giornaliero consente fino a 49.152 token aggiuntivi fra i due output per esecuzione. A [4,50 USD per milione di token di output Gemini 3.5 Flash Batch globale](https://cloud.google.com/model-garden/pricing) sono circa 6,64 USD in 30 esecuzioni a pieno incremento. Lo storico ridotto può abbassare il costo di input. Tenere conto di retry, concorrenza dei dossier, storage GCS dei prefissi separati, log, monitor indipendente e metriche. Verificare prezzi regionali e consumi prima del GO. Per le risorse aggiuntive introdotte dal monitor vedere la guida operativa.
