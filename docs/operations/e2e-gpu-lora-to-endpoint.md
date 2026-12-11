# E2E Verification Runbook: Catalog Model -> LoRA -> Worker Crash/Resume -> Endpoint Invoke (Review #3)

Ten runbook dokumentuje powtarzalny przebieg end-to-end od wgrania małego modelu do katalogu, przez trening LoRA, przerwanie workera i wznowienie z atomowego checkpointu, po eksport dostrojonego modelu i wywołanie `POST /endpoints/{id}/invoke`.

## 1. Uruchomienie stosu (Compose / lokalny backend)

```bash
cp compose.env.example .env
# Uzupełnij POSTGRES_PASSWORD, MINIO_PASSWORD, SECRET_KEY, XGPU_ADMIN_PASSWORD
docker compose up -d
```

Sprawdź gotowość control plane:
```bash
curl -sf http://localhost:8080/api/health/ready | jq .
```

## 2. Uruchomienie agenta (natywnie bez Dockera lub w Dockerze)

### Wariant A — Natywnie na Windows / Linux (przez XGPU Desktop lub CLI, bez Dockera)
```bash
export XGPU_BACKEND_URL="http://localhost:8080/api"
export XGPU_SERVER_TOKEN="<token-z-POST-/servers>"
export XGPU_RUNNER="native"
export XGPU_CAPABILITIES="lora-finetune,inference-server,ai-inference"
export XGPU_GPUS="auto"   # lub "none" na hoście CPU
./xgpu-agent
```

### Wariant B — Kontenerowo (VPS / K8s z NVIDIA GPU)
```bash
export XGPU_RUNNER="docker"
export XGPU_GPUS="auto"
./xgpu-agent
```

## 3. Powtarzalny przebieg testu E2E (`scripts/e2e_lora_checkpoint_endpoint.py`)

Skrypt uruchamia kompletny scenariusz przeciwko działającemu API:
1. Rejestruje mały model bazowy (np. `tiny-lm` z katalogu) oraz mały dataset treningowy JSONL.
2. Zleca zadanie `lora-finetune` (`device=cuda` na prawdziwym GPU lub `device=cpu` do szybkiej weryfikacji na VM bez GPU).
3. Monitoruje zapis generacji checkpointu (`checkpoints/gen-000001/manifest.json`), po czym symuluje awarię workera (przerwanie procesu `SIGKILL` / utratę dzierżawy `LOST`).
4. Weryfikuje, że druga próba wznawia trening od zapisanej generacji checkpointu i kończy się `SUCCEEDED`, eksportując nowy `AiModel` (`result.ai_model_id`).
5. Tworzy `InferenceEndpoint` dla wyeksportowanego `ai_model_id` i wysyła `POST /endpoints/{id}/invoke`, potwierdzając otrzymanie niepustej odpowiedzi z dostrojonego modelu.

```bash
# Na maszynie z prawdziwym GPU (z opcjonalnym przerwaniem i restartem workera w połowie treningu):
python3 scripts/e2e_lora_checkpoint_endpoint.py \
  --backend-url http://localhost:8080/api \
  --email admin@xgpu.local \
  --password "$XGPU_ADMIN_PASSWORD" \
  --model-dir ./tiny-model \
  --dataset-file ./train.jsonl \
  --device CUDA \
  --interrupt-cmd "pkill -9 xgpu-agent && nohup ./xgpu-agent >/tmp/xgpu-agent.log 2>&1 &"

# Na maszynie CPU (np. CI / zdalna VM bez GPU):
python3 scripts/e2e_lora_checkpoint_endpoint.py \
  --backend-url http://localhost:8080/api \
  --email admin@xgpu.local \
  --password "$XGPU_ADMIN_PASSWORD" \
  --model-dir ./tiny-model \
  --dataset-file ./train.jsonl \
  --device CPU
```
