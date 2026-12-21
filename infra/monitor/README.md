# Monitor di produzione BehindBars

Il controllo usa `scripts/scheduler_watchdog.py` e la funzione pura `classify` di `scripts/scheduler_outcome.py`. Il servizio è separato dall'applicazione che sorveglia. Non ha accesso al database, a Gemini, a SES o ai segreti dell'applicazione. Non modifica job né invia richieste di recupero.

## Risorse

Progetto `playground-maroffo`, regione `europe-west1`. I nomi sotto identificano le risorse operative. Questi file non vengono applicati dalla root Terraform del progetto.

| Componente | Configurazione |
| --- | --- |
| Log Router | Sink `behindbars-prod-watchdog` con [filtro](sink.filter) verso il bucket Logging regionale omonimo. Solo tentativi dei quattro job ed eventi applicativi di esito. Conservazione 30 giorni. |
| Lettore | Account `behindbars-prod-watchdog` con `roles/logging.viewAccessor` sulla sola vista `_AllLogs` di quel bucket. |
| Cloud Run | Servizio interno autenticato `behindbars-prod-watchdog`, CPU su richiesta, 1 vCPU, 512 MiB, 0–1 istanze, concorrenza 1, timeout 150 s. |
| Scheduler | POST alla radice ogni cinque minuti UTC. OIDC con audience uguale alla URL di servizio e account `behindbars-prod-scheduler`, invoker limitato al servizio. Deadline 170 s, un retry dopo 30 s. |
| Metriche | [Segnale di attività](heartbeat.yaml) e [problemi irrisolti](issues.yaml). La seconda metrica usa solo job e motivo come etichette applicative. |
| Monitoring | [Assenza per 15 min](heartbeat-policy.json) e [problemi aperti](issue-policy.json), con notifiche di apertura e chiusura sul canale email esistente. Aggiungere `notificationChannels` dalle impostazioni live approvate, senza esportare indirizzi nel repository. |

Al posto di un nuovo permesso di scrittura delle metriche nel progetto, il servizio emette eventi JSON verso stdout. Il contatore dei problemi riceve un campione per coppia job/motivo a ogni controllo con almeno uno slot ancora irrisolto. La somma su 600 s con retest di 60 s smette di generare allarme dopo il recupero e lo scorrimento della finestra. La perdita del controllo è coperta separatamente dalla condizione di assenza. Dopo una nuova installazione verificare sempre il primo campione. Una lettura incompleta o fallita interrompe il ciclo senza emettere heartbeat.

## Correlazione e limiti

* `LOG_VIEW` identifica la vista regionale completa, `MONITOR_FROM` esclude esecuzioni precedenti alla strumentazione. Primo avvio con `2026-12-21T13:34:00Z`. Si ricalcolano gli ultimi 28 giorni. Dopo questo intervallo un incidente non riconciliato esce dalla finestra, quindi registrare i casi persistenti nel processo operativo prima della scadenza.
* Si enumerano gli orari attesi in Europe/Rome, scartando gli ultimi cinque minuti per assorbire ritardi dei log. Lo slot mancante viene segnalato dopo ulteriori dieci minuti. Le scadenze di `classify` partono dall'ora pianificata, valutata al netto di quel margine.
* Il job e l'istante pianificato del risultato applicativo individuano lo slot. I log Scheduler sono raggruppati per istante del tentativo nella finestra di 30 minuti per collect, quattro ore per gli altri job. Un retry eccezionalmente tardivo può rendere ambiguo il solo segnale HTTP. Controllare i log originali prima di intervenire. Il completamento del batch è associato solo tramite il proprio ID, anche se arriva in un altro slot. Se Vertex non produce alcun evento viene rilevato il risultato mancante dopo 60 minuti dalla submission. Il monitor non interroga Vertex né può certificare l'effettiva consegna di un messaggio alla casella.
* In produzione la funzione aveva retry Eventarc disattivati. L'aggiornamento del codice ne ha conservato la configurazione. Il monitor accetta un recupero successivo senza dare per scontato che ci sarà. Non abilitare replay automatici senza verificare gli effetti sulle scritture narrative.
* Un evento `watchdog_issue` contiene il motivo, il numero di slot e il più vecchio. Se il recupero è verificato ma non compare nei log, con autorizzazione si può impostare `RESOLVED_SLOTS` a una lista JSON di singole occorrenze, ad esempio `["collect/2026-12-21T14:00:00+00:00"]`. La freschezza a 24 ore non è escludibile. Non usare dati di produzione nei test.
* [Il filtro proposto per la policy condivisa](legacy.filter) conserva gli altri job e le altre regioni. Il controllo stesso è coperto dall'assenza del segnale di attività. Verificare che ID, condizioni e filtro precedente coincidano prima di aggiornare esclusivamente la condizione interessata. Non sostituire i canali né disattivare la policy globale.

## Verifica e rollback

Testare localmente con `uv run --python 3.13 --frozen pytest -q tests/test_scheduler_outcome.py tests/test_scheduler_watchdog.py`. Per l'immagine usare [Dockerfile](Dockerfile) con contesto minimo contenente `README.md`, `pyproject.toml`, `uv.lock` e i due moduli in `scripts/`. Identificare l'immagine tramite digest immutabile. Non caricare dump, archivi o file locali.

Dopo il deploy verificare chiamate 200 e campioni di heartbeat ogni cinque minuti. Per il primo collect controllare che il bucket contenga `AttemptStarted`, `AttemptFinished`, `scheduled_job_result` e, in caso di submission, il `batch_result` corrispondente. Controllare che la revisione continui a ricevere campioni anche in assenza di errori. Verificare su dati sintetici 503 recuperato, tentativi esauriti, output invalido, mancata esecuzione e interruzione del monitor. Non inviare incidenti di prova al canale reale.

Per rollback, con GO, ripristinare prima la copertura dei job sulla policy originaria e verificare la ricezione delle metriche. Poi ripristinare la revisione precedente del monitor o sospenderne il job e disabilitare le due policy dedicate. Nessuna eliminazione del bucket o dei dati. I costi aggiuntivi dipendono da 288 richieste giornaliere, CPU e memoria attive, un job Scheduler, log duplicati nel solo bucket filtrato, metriche e alerting.

## Verifiche del 21 dicembre 2026

La revisione applicativa `behindbars-prod-00094-doz` usa il merge `fdb6c2e`. La migrazione 010 è stata controllata tramite l'endpoint amministrativo eseguito in-process su Cloud Run per evitare di esporre la chiave nei log di accesso. Verificati versione 010, nuova colonna e vincolo di unicità. La precedente revisione web era `behindbars-prod-00089-m68`. Nessun recupero automatico del digest del 20 dicembre.

La funzione precedente `00006-cuw` aveva 1 GiB, una CPU e timeout di 540 s. Nel periodo di sette giorni osservato ha registrato 334 superamenti di memoria. La prima revisione del nuovo codice `00007-kas` ha registrato un ulteriore superamento a 1.060 MiB pur avendo emesso un evento di completamento. Il picco nei messaggi di sistema osservati è 1.129 MiB. Il file di contesto ha dimensione di circa 146 MB prima della deserializzazione. È una fonte plausibile di pressione sulla memoria, senza una misura delle allocazioni per funzione. La revisione `00008-biv` mantiene codice, CPU e timeout e porta la memoria a 2 GiB. Confrontare i log di sistema che contengono `Memory limit` e la metrica di utilizzo memoria per revisione. Il GiB aggiuntivo costa circa 0,15 USD per 60.000 secondi attivi a 0,0000025 USD/GiB-s, prima di sconti e franchigie.

Per il rilascio sono stati usati aggiornamenti mirati. Il bucket Terraform di BehindBars non conteneva stato e il modulo della funzione differiva dai valori reali. Il modulo allinea CPU, memoria e timeout di produzione. Riconciliare lo stato e la differenza di configurazione dei retry Eventarc prima di un futuro apply. Non inizializzare un nuovo stato sulle risorse live.
