# 临时双卡推理栈（加压测试专用，跑完执行 cleanup 删除）
# GPU0: LLM 副本 A；GPU1: LLM 副本 B + TTS + Embedding；ASR 走 CPU；Weaviate CPU。
param([string]$action = "up")

$names = @("simx-llm0", "simx-llm1", "simx-tts", "simx-embed", "simx-asr", "simx-weaviate")

if ($action -eq "down") {
    foreach ($n in $names) { docker rm -f $n 2>$null | Out-Null }
    Write-Output "removed: $($names -join ', ')"
    exit 0
}

foreach ($n in $names) { docker rm -f $n 2>$null | Out-Null }

# 1) Weaviate（向量库，CPU）
docker run -d --name simx-weaviate `
    -p 8090:8080 -p 50061:50051 `
    -e CLUSTER_HOSTNAME=sim-node `
    docker.m.daocloud.io/semitechnologies/weaviate:1.27.10 `
    --host 0.0.0.0 --port 8080 --scheme http | Out-Null

# 2) Embedding（GPU1，只占少量显存）
docker run -d --name simx-embed --gpus all `
    -e CUDA_VISIBLE_DEVICES=1 -e VLLM_MEMORY_PROFILER_ESTIMATE_CUDAGRAPHS=0 `
    -p 8101:8000 `
    -v "C:\CX-O\CXHMS\Qwen3-Embedding-0.6B:/models/Qwen3-Embedding-0.6B" `
    vllm/vllm-openai:latest `
    --model /models/Qwen3-Embedding-0.6B --served-model-name nomic-embed-text `
    --runner pooling --host 0.0.0.0 --port 8000 --tensor-parallel-size 1 `
    --gpu-memory-utilization 0.10 --max-model-len 2048 `
    --no-enable-prefix-caching --enforce-eager --attention-backend triton_attn | Out-Null

# 3) TTS（GPU1）
docker run -d --name simx-tts --gpus all `
    -e CUDA_VISIBLE_DEVICES=1 -e MY_TTS_BACKEND=vllm `
    -p 8094:8094 `
    -v "C:\CX-O\CX-O-SERVER\data\ref_audio_assets:/workspace/ref_assets:ro" `
    -v "C:\CX-O\models:/workspace/models" `
    cosyvoice-vllm:latest `
    python /workspace/server.py --model_dir /workspace/models/Fun-CosyVoice3-0.5B-2512 `
    --host 0.0.0.0 --port 8094 --device cuda:0 --bf16 `
    --stream-hop-len 5 --flow-steps 1 --flow-cfg-rate 0 --vllm `
    --tmp_dir /tmp --assets_dir /tmp --warmup-ref-assets /workspace/ref_assets | Out-Null

# 4) ASR（CPU，SenseVoice）
docker run -d --name simx-asr `
    -e CUDA_VISIBLE_DEVICES= -e ASR_DEVICE=cpu `
    -p 8005:8005 `
    -v "C:\CX-O\CX-O-SERVER\sensevoice:/app/sensevoice:ro" `
    -v "C:\CX-O\CX-O-SERVER\api_server.py:/app/api_server.py:ro" `
    -v "C:\CX-O\CX-O-SERVER\asr_container:/app/asr_container:ro" `
    -v "C:\CX-O\CX-O-SERVER\data\voiceprint:/app/data/voiceprint:ro" `
    -v "cx-o_asr-models:/root/.cache/modelscope:rw" `
    cx-o-asr-sensevoice python /app/api_server.py | Out-Null

# 5) LLM 副本 A（GPU0，独占）
docker run -d --name simx-llm0 --gpus all `
    -e CUDA_VISIBLE_DEVICES=0 -e VLLM_MEMORY_PROFILER_ESTIMATE_CUDAGRAPHS=0 `
    -p 8003:8000 -v gemma4-models:/models:ro `
    vllm/vllm-openai:latest `
    --model /models/gemma-4-e4b-it --quantization bitsandbytes --load-format auto `
    --dtype bfloat16 --max-model-len 16384 --gpu-memory-utilization 0.90 `
    --tensor-parallel-size 1 --max-num-seqs 16 --host 0.0.0.0 --port 8000 `
    --served-model-name gemma4-e4b --attention-backend triton_attn `
    --enable-auto-tool-choice --tool-call-parser gemma4 --reasoning-parser gemma4 `
    '--limit-mm-per-prompt={"image":999,"video":999}' | Out-Null

# 6) LLM 副本 B（GPU1，与 TTS/Embedding 共享）
docker run -d --name simx-llm1 --gpus all `
    -e CUDA_VISIBLE_DEVICES=1 -e VLLM_MEMORY_PROFILER_ESTIMATE_CUDAGRAPHS=0 `
    -p 8004:8000 -v gemma4-models:/models:ro `
    vllm/vllm-openai:latest `
    --model /models/gemma-4-e4b-it --quantization bitsandbytes --load-format auto `
    --dtype bfloat16 --max-model-len 16384 --gpu-memory-utilization 0.52 `
    --tensor-parallel-size 1 --max-num-seqs 12 --host 0.0.0.0 --port 8000 `
    --served-model-name gemma4-e4b --attention-backend triton_attn `
    --enable-auto-tool-choice --tool-call-parser gemma4 --reasoning-parser gemma4 `
    '--limit-mm-per-prompt={"image":999,"video":999}' | Out-Null

docker ps --filter "name=simx-" --format "{{.Names}}`t{{.Status}}`t{{.Ports}}"
