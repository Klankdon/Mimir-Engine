<script lang="ts">
  import { tick, onMount, onDestroy } from 'svelte';

  interface ChatMessage {
    sender: 'Mimir' | 'User';
    text: string;
    imageDataUrl?: string | null;
    imageName?: string | null;
  }

  interface AvailableModel {
    id: string;
    modelName: string;
    friendlyName: string;
    targetRole: string;
  }

  const MAX_TEXTAREA_HEIGHT = 160;

  let inputMessage = $state('');
  let isGenerating = $state(false);
  let chatHistoryContainer: HTMLDivElement;
  let chatInputTextarea: HTMLTextAreaElement;
  let fileInputRef: HTMLInputElement;

  // Image upload toggle & staged attachment state
  let imageUploadEnabled = $state(true);
  let attachedFile = $state<File | null>(null);
  let attachedPreviewUrl = $state<string | null>(null);

  let messages = $state<ChatMessage[]>([
    {
      sender: 'Mimir',
      text: 'Mimir Engine client initialized. Send a message to test active memory retrieval and stream passthrough.'
    }
  ]);

  let codeOutput = $state('// Vibe code output preview will stream or render here...');
  let scratchpadNotes = $state(
    '// Architectural Scratchpad & Rationale:\n// Document the "why" behind specific code choices here (e.g., why asyncpg pooling was selected over standard psycopg2 for concurrency, or how vector cosine distance optimization works).'
  );

  // Dynamic model integration state
  let availableModels = $state<AvailableModel[]>([]);
  let selectedModel = $state('');

  onMount(async () => {
    try {
      const res = await fetch('/api/providers');
      if (res.ok) {
        const providers = await res.json();
        let extracted: AvailableModel[] = [];
        for (const p of providers) {
          if (p.enabled && p.models) {
            for (const m of p.models) {
              extracted.push({
                id: m.id || m.modelName,
                modelName: m.modelName,
                friendlyName: m.friendlyName || m.modelName,
                targetRole: m.targetRole || 'chat'
              });
            }
          }
        }
        availableModels = extracted;
        if (extracted.length > 0) {
          const vibeModel = extracted.find((m) => m.targetRole === 'vibe') || extracted[0];
          selectedModel = vibeModel.modelName;
        }
      }
    } catch (err) {
      console.error('Failed to load upstream models for Vibe deck:', err);
    }
  });

  onDestroy(() => {
    if (attachedPreviewUrl) {
      URL.revokeObjectURL(attachedPreviewUrl);
    }
  });

  function resizeTextarea() {
    if (!chatInputTextarea) return;
    chatInputTextarea.style.height = 'auto';
    const nextHeight = Math.min(chatInputTextarea.scrollHeight, MAX_TEXTAREA_HEIGHT);
    chatInputTextarea.style.height = `${Math.max(nextHeight, 38)}px`;
  }

  function clearAttachment() {
    if (attachedPreviewUrl) {
      URL.revokeObjectURL(attachedPreviewUrl);
    }
    attachedFile = null;
    attachedPreviewUrl = null;
    if (fileInputRef) {
      fileInputRef.value = '';
    }
  }

  function handleFileSelect(e: Event) {
    const target = e.target as HTMLInputElement;
    const file = target.files?.[0];
    if (!file) return;

    if (attachedPreviewUrl) {
      URL.revokeObjectURL(attachedPreviewUrl);
    }
    attachedFile = file;
    attachedPreviewUrl = URL.createObjectURL(file);
    imageUploadEnabled = true;
  }

  function readFileAsDataUrl(file: File): Promise<string> {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(file);
    });
  }

  function handleInputKeyDown(e: KeyboardEvent) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendMessage();
    }
  }

  async function scrollToBottom() {
    await tick();
    if (chatHistoryContainer) {
      chatHistoryContainer.scrollTop = chatHistoryContainer.scrollHeight;
    }
  }

  async function sendMessage() {
    const hasActiveImage = Boolean(imageUploadEnabled && attachedFile);
    const trimmedText = inputMessage.trim();

    if ((!trimmedText && !hasActiveImage) || isGenerating) return;

    const outgoingText = inputMessage;
    const fileToSend = hasActiveImage ? attachedFile : null;
    const previewToShow = hasActiveImage ? attachedPreviewUrl : null;
    const fileNameToShow = fileToSend ? fileToSend.name : null;

    let imageDataUrl: string | null = null;
    if (fileToSend) {
      try {
        imageDataUrl = await readFileAsDataUrl(fileToSend);
      } catch (err) {
        console.error('Failed to read attached image:', err);
        return;
      }
    }

    // Clear composer state
    inputMessage = '';
    clearAttachment();
    await tick();
    resizeTextarea();

    messages = [
      ...messages,
      {
        sender: 'User',
        text: outgoingText,
        imageDataUrl: previewToShow,
        imageName: fileNameToShow
      }
    ];
    await scrollToBottom();

    messages = [...messages, { sender: 'Mimir', text: '' }];
    const targetMessageIndex = messages.length - 1;
    isGenerating = true;

    // Reset code output pane for fresh run
    codeOutput = '';

    try {
      const historyPayload = messages
        .slice(0, -1) // exclude empty assistant placeholder
        .filter((m) => m.text.trim() || m.imageDataUrl)
        .map((m, idx, arr) => {
          const isLatestUserMsg = idx === arr.length - 1 && m.sender === 'User';
          if (isLatestUserMsg && imageDataUrl) {
            return {
              role: 'user',
              content: [
                ...(m.text ? [{ type: 'text', text: m.text }] : []),
                {
                  type: 'image_url',
                  image_url: { url: imageDataUrl }
                }
              ]
            };
          }
          return {
            role: m.sender === 'User' ? 'user' : 'assistant',
            content: m.text
          };
        });

      const payload = {
        model: selectedModel || '',
        stream: true,
        image_enabled: imageUploadEnabled,
        messages: historyPayload
      };

      const res = await fetch('/v1/chat/completions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });

      if (!res.ok || !res.body) {
        messages[targetMessageIndex].text = '⚠️ Error: Failed to connect to proxy downstream.';
        return;
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let rawFullText = '';

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed || trimmed.startsWith(':')) continue;
          if (trimmed === 'data: [DONE]') break;

          if (trimmed.startsWith('data: ')) {
            try {
              const parsed = JSON.parse(trimmed.slice(6));

              if (parsed.error) {
                messages[targetMessageIndex].text = `⚠️ Upstream Error: ${parsed.error}`;
                await scrollToBottom();
                break;
              }

              const token = parsed.choices?.[0]?.delta?.content || parsed.choices?.[0]?.text || '';

              if (token) {
                rawFullText += token;

                const codeMatches = [...rawFullText.matchAll(/```(?:\w+)?\n([\s\S]*?)(?:```|$)/g)];
                if (codeMatches.length > 0) {
                  codeOutput = codeMatches.map((m) => m[1]).join('\n\n// --- NEXT BLOCK ---\n\n');
                }

                messages[targetMessageIndex].text = rawFullText;
                await scrollToBottom();
              }
            } catch (err) {}
          }
        }
      }
    } catch (err) {
      console.error('Failed to execute stream completion:', err);
      messages[targetMessageIndex].text =
        '⚠️ Connection error. Check upstream backend status in Integrations Hub.';
    } finally {
      isGenerating = false;
      await scrollToBottom();
    }
  }
</script>

<div class="workspace-grid">
  <!-- Left Side: Chat Interface -->
  <div class="chat-container">
    <div class="panel-header chat-header-row">
      <span>💬 Chat Workspace</span>
      <div class="model-selector-wrapper">
        <label for="vibe-model-select" class="selector-label">Model:</label>
        <select id="vibe-model-select" bind:value={selectedModel} class="model-select-dropdown">
          {#if availableModels.length === 0}
            <option value="">Default (No models loaded)</option>
          {:else}
            {#each availableModels as m}
              <option value={m.modelName}>
                {m.friendlyName} ({m.targetRole})
              </option>
            {/each}
          {/if}
        </select>
      </div>
    </div>

    <div class="chat-history" bind:this={chatHistoryContainer}>
      {#each messages as msg}
        <div class="chat-bubble {msg.sender.toLowerCase()}">
          <span class="sender">{msg.sender}:</span>
          {#if msg.imageDataUrl}
            <div class="bubble-attachment">
              <img src={msg.imageDataUrl} alt={msg.imageName || 'Uploaded image'} />
              {#if msg.imageName}
                <span class="attachment-caption">{msg.imageName}</span>
              {/if}
            </div>
          {/if}
          {#if msg.text || (isGenerating && msg === messages[messages.length - 1])}
            <p>{msg.text || (isGenerating && msg === messages[messages.length - 1] ? '▋' : '')}</p>
          {/if}
        </div>
      {/each}
    </div>

    {#if attachedFile}
      <div class="attachment-strip">
        <div class="attachment-meta">
          {#if attachedPreviewUrl}
            <img src={attachedPreviewUrl} alt={attachedFile.name} class="thumb-preview" />
          {/if}
          <span class="file-name">{attachedFile.name}</span>
        </div>
        <div class="attachment-actions">
          <button
            type="button"
            class="mini-btn"
            onclick={() => (imageUploadEnabled = !imageUploadEnabled)}
          >
            {imageUploadEnabled ? 'Attached: ON' : 'Attached: OFF'}
          </button>
          <button type="button" class="mini-btn danger" onclick={clearAttachment}>
            Remove
          </button>
        </div>
      </div>
    {/if}

    <div class="chat-input-bar">
      <input
        bind:this={fileInputRef}
        type="file"
        accept="image/*"
        class="sr-only-file"
        onchange={handleFileSelect}
      />

      <button
        type="button"
        class="icon-toggle-btn {imageUploadEnabled ? 'active' : 'muted'}"
        title={imageUploadEnabled ? 'Image upload enabled (click to attach image)' : 'Image upload disabled'}
        onclick={() => {
          if (!imageUploadEnabled) {
            imageUploadEnabled = true;
          } else {
            fileInputRef?.click();
          }
        }}
        disabled={isGenerating}
      >
        🖼️
      </button>

      <label class="mode-switch" title="Toggle whether image attachments are sent with prompts">
        <input type="checkbox" bind:checked={imageUploadEnabled} disabled={isGenerating} />
        <span>Img</span>
      </label>

      <textarea
        bind:this={chatInputTextarea}
        bind:value={inputMessage}
        rows={1}
        placeholder={isGenerating
          ? 'Mimir is processing...'
          : 'Type a message... (Enter to send, Shift+Enter for new line)'}
        disabled={isGenerating}
        oninput={resizeTextarea}
        onkeydown={handleInputKeyDown}
      ></textarea>

      <button
        onclick={sendMessage}
        disabled={isGenerating || (!inputMessage.trim() && !(imageUploadEnabled && attachedFile))}
      >
        {isGenerating ? 'Streaming...' : 'Send'}
      </button>
    </div>
  </div>

  <!-- Right Side: Stacked Vibe Dashboard -->
  <div class="dashboard-stack">
    <!-- Top Pane: Vibe Code Output / Terminal -->
    <div class="stack-pane">
      <div class="panel-header">⚡ Vibe Code & Terminal Output</div>
      <div class="pane-content code-pane">
        <pre><code>{codeOutput}</code></pre>
      </div>
    </div>

    <!-- Bottom Pane: Architectural Scratchpad & Educational Rationale -->
    <div class="stack-pane">
      <div class="panel-header">💡 Architectural Scratchpad & Educational Rationale</div>
      <div class="pane-content notes-pane">
        <textarea
          bind:value={scratchpadNotes}
          placeholder="Capture the 'why' behind implementation choices, trade-offs, and conceptual notes..."
        ></textarea>
      </div>
    </div>
  </div>
</div>

<style>
  .workspace-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
    height: 100%;
    box-sizing: border-box;
  }

  .panel-header {
    background: rgba(15, 23, 42, 0.9);
    padding: 10px 16px;
    font-size: 0.82rem;
    font-weight: 700;
    letter-spacing: 0.5px;
    color: #38bdf8;
    border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  }

  .chat-header-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
  }

  .model-selector-wrapper {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .selector-label {
    font-size: 0.75rem;
    color: rgba(255, 255, 255, 0.6);
  }

  .model-select-dropdown {
    background: rgba(0, 0, 0, 0.5);
    border: 1px solid rgba(56, 189, 248, 0.3);
    color: #38bdf8;
    font-size: 0.78rem;
    font-weight: bold;
    padding: 3px 8px;
    border-radius: 4px;
    outline: none;
    cursor: pointer;
  }

  .chat-container {
    display: flex;
    flex-direction: column;
    background: rgba(15, 23, 42, 0.4);
    border-radius: 10px;
    border: 1px solid rgba(255, 255, 255, 0.08);
    overflow: hidden;
    height: 100%;
  }

  .chat-history {
    flex: 1;
    padding: 16px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .chat-bubble {
    max-width: 80%;
    padding: 10px 14px;
    border-radius: 8px;
    font-size: 0.88rem;
    line-height: 1.4;
    white-space: pre-wrap;
    overflow-wrap: break-word;
    word-break: break-word;
  }

  .chat-bubble.mimir {
    background: rgba(56, 189, 248, 0.1);
    border: 1px solid rgba(56, 189, 248, 0.2);
    align-self: flex-start;
  }

  .chat-bubble.user {
    background: rgba(168, 85, 247, 0.15);
    border: 1px solid rgba(168, 85, 247, 0.3);
    align-self: flex-end;
  }

  .bubble-attachment {
    margin-bottom: 8px;
  }

  .bubble-attachment img {
    max-width: 240px;
    max-height: 180px;
    border-radius: 6px;
    display: block;
    object-fit: cover;
  }

  .attachment-caption {
    display: block;
    font-size: 0.72rem;
    color: rgba(255, 255, 255, 0.65);
    margin-top: 4px;
  }

  .sender {
    font-weight: bold;
    font-size: 0.72rem;
    color: rgba(255, 255, 255, 0.5);
    display: block;
    margin-bottom: 4px;
  }

  p {
    margin: 0;
  }

  .attachment-strip {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 12px;
    background: rgba(15, 23, 42, 0.85);
    border-top: 1px solid rgba(255, 255, 255, 0.08);
    font-size: 0.78rem;
  }

  .attachment-meta {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }

  .thumb-preview {
    width: 32px;
    height: 32px;
    border-radius: 4px;
    object-fit: cover;
    flex-shrink: 0;
  }

  .file-name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    color: #e2e8f0;
  }

  .attachment-actions {
    display: flex;
    gap: 6px;
    flex-shrink: 0;
  }

  .mini-btn {
    padding: 4px 8px;
    font-size: 0.72rem;
    border-radius: 4px;
    background: rgba(56, 189, 248, 0.18);
    color: #bae6fd;
    border: 1px solid rgba(56, 189, 248, 0.35);
  }

  .mini-btn.danger {
    background: rgba(239, 68, 68, 0.18);
    color: #fecaca;
    border-color: rgba(239, 68, 68, 0.35);
  }

  .chat-input-bar {
    display: flex;
    align-items: flex-end;
    padding: 12px;
    background: rgba(0, 0, 0, 0.3);
    border-top: 1px solid rgba(255, 255, 255, 0.08);
    gap: 8px;
  }

  .sr-only-file {
    display: none;
  }

  .icon-toggle-btn {
    padding: 8px 10px;
    background: rgba(15, 23, 42, 0.9);
    color: #e2e8f0;
    border: 1px solid rgba(56, 189, 248, 0.3);
    flex-shrink: 0;
  }

  .icon-toggle-btn.muted {
    opacity: 0.5;
  }

  .mode-switch {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 8px 8px;
    border-radius: 6px;
    background: rgba(15, 23, 42, 0.8);
    border: 1px solid rgba(255, 255, 255, 0.1);
    color: #cbd5e1;
    font-size: 0.76rem;
    cursor: pointer;
    flex-shrink: 0;
    user-select: none;
  }

  .chat-input-bar textarea {
    flex: 1;
    min-height: 38px;
    max-height: 160px;
    padding: 8px 12px;
    border-radius: 6px;
    border: 1px solid rgba(255, 255, 255, 0.1);
    background: rgba(15, 23, 42, 0.8);
    color: #fff;
    font-family: inherit;
    font-size: 0.88rem;
    line-height: 1.4;
    resize: none;
    overflow-y: auto;
    white-space: pre-wrap;
    overflow-wrap: break-word;
    word-break: break-word;
    box-sizing: border-box;
  }

  .chat-input-bar textarea:disabled {
    opacity: 0.5;
  }

  button {
    padding: 8px 16px;
    border-radius: 6px;
    border: none;
    background: #38bdf8;
    color: #0b0f17;
    font-weight: bold;
    cursor: pointer;
    font-size: 0.88rem;
    flex-shrink: 0;
  }

  button:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .dashboard-stack {
    display: flex;
    flex-direction: column;
    gap: 12px;
    height: 100%;
  }

  .stack-pane {
    flex: 1;
    display: flex;
    flex-direction: column;
    background: rgba(15, 23, 42, 0.4);
    border-radius: 10px;
    border: 1px solid rgba(255, 255, 255, 0.08);
    overflow: hidden;
  }

  .pane-content {
    flex: 1;
    padding: 12px;
    overflow-y: auto;
    font-family: monospace;
    font-size: 0.84rem;
  }

  .code-pane pre {
    margin: 0;
    color: #e2e8f0;
    white-space: pre-wrap;
  }

  .notes-pane textarea {
    width: 100%;
    height: 100%;
    background: transparent;
    border: none;
    color: #cbd5e1;
    font-family: inherit;
    font-size: 0.86rem;
    resize: none;
    box-sizing: border-box;
    outline: none;
  }
</style>
