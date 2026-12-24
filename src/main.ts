import { createInterface } from 'node:readline';
import process from 'node:process';
import { spawnSync } from 'node:child_process';
import { createServer } from 'node:http';
import { join, basename } from 'node:path';
import { unlinkSync, writeFileSync, mkdirSync, appendFileSync, existsSync, copyFileSync, readFileSync, readdirSync, renameSync } from 'node:fs';
import { homedir } from 'node:os';

import { WeChatApi } from './wechat/api.js';
import { saveAccount, loadLatestAccount, type AccountData } from './wechat/accounts.js';
import { startQrLogin, waitForQrScan } from './wechat/login.js';
import { createMonitor, type MonitorCallbacks } from './wechat/monitor.js';
import { createSender } from './wechat/send.js';
import { downloadImage, extractText, extractQuotePrefix, extractFirstImageUrl, extractFirstFileItem, downloadFile } from './wechat/media.js';
import { analyzeImage } from './wechat/vision.js';
import { createSessionStore, type Session } from './session.js';
import { routeCommand, type CommandContext, type CommandResult } from './commands/router.js';
import { claudeQuery, type QueryOptions } from './claude/provider.js';
import { TurnRouter } from './claude/turn-router.js';
import { filterToolNoise } from './claude/tool-noise-filter.js';
import { loadConfig, saveConfig } from './config.js';
import { logger } from './logger.js';
import { DATA_DIR } from './constants.js';
import { MessageType, MessageItemType, type WeixinMessage } from './wechat/types.js';
import { loadPendingQueue, savePendingQueue, type PendingItem } from './pending-queue.js';

// Streaming output file for real-time dashboard
const STREAM_OUTPUT_FILE = join(DATA_DIR, 'stream_output.txt');

// ---------------------------------------------------------------------------
// Process-level resilience
// ---------------------------------------------------------------------------
// A transient network/DNS failure (e.g. Wi-Fi adapter handover by nekodrop)
// must never take down the whole bridge. Log it and keep the daemon alive.
process.on('unhandledRejection', (reason: unknown) => {
  logger.error('Unhandled promise rejection (kept alive)', {
    error: reason instanceof Error ? reason.message : String(reason),
  });
});
process.on('uncaughtException', (err: Error) => {
  logger.error('Uncaught exception (kept alive)', {
    error: err instanceof Error ? err.message : String(err),
  });
});

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const MAX_MESSAGE_LENGTH = 4000;

// Extensions eligible for auto-push when detected in Claude's response
const AUTO_PUSH_EXTENSIONS = new Set([
  '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg', '.ico',
  '.pdf', '.doc', '.docx', '.ppt', '.pptx', '.rtf',
  '.txt', '.md',
  '.csv', '.xlsx', '.xls',
  '.mp3', '.wav', '.m4a', '.mp4', '.mov',
]);

/** Extract local file paths from Claude's response text. */
function extractFilePathsFromText(text: string, cwd: string): string[] {
  const paths: string[] = [];
  // Match absolute paths (macOS/Linux), tilde paths, and Windows paths with a file extension
  const regex = /(?:\/(?:Users|home|tmp|var|etc)\/[^\s`'"()\[\]{}|<>]+\.\w+|~\/[^\s`'"()\[\]{}|<>]+\.\w+|[A-Za-z]:[\\\/][^\s`'"()\[\]{}|<>]+\.\w+)/g;
  let match: RegExpExecArray | null;
  while ((match = regex.exec(text)) !== null) {
    const raw = match[0];
    const resolved = raw.startsWith('~')
      ? raw.replace(/^~/, homedir())
      : raw;
    paths.push(resolved);
  }
  return paths;
}

/** Split text into blocks at paragraph boundaries (double newlines). */
function parseBlocks(text: string): string[] {
  return text.split(/\n\n+/).filter(block => block.length > 0);
}

/** Find a safe split point that won't break markdown formatting. */
function findSafeSplitPoint(text: string, maxLen: number): number {
  // Try newline first (preserves list items, paragraphs)
  let idx = text.lastIndexOf('\n', maxLen);
  if (idx >= maxLen * 0.3) return idx;

  // Try sentence-ending punctuation
  const sentenceEnd = /[。！？.!?]$/;
  for (let i = maxLen; i >= maxLen * 0.5; i--) {
    if (sentenceEnd.test(text.slice(i - 1, i))) return i;
  }

  // Try space (won't split mid-word or mid-markdown)
  idx = text.lastIndexOf(' ', maxLen);
  if (idx >= maxLen * 0.3) return idx;

  // Last resort: hard cut
  return maxLen;
}

/** Fallback: split a single oversized block at safe boundaries. */
function splitByNewline(text: string, maxLen: number): string[] {
  const chunks: string[] = [];
  let remaining = text;
  while (remaining.length > 0) {
    if (remaining.length <= maxLen) {
      chunks.push(remaining);
      break;
    }
    const splitIdx = findSafeSplitPoint(remaining, maxLen);
    chunks.push(remaining.slice(0, splitIdx));
    remaining = remaining.slice(splitIdx).replace(/^\n+/, '');
  }
  return chunks;
}

/**
 * Card-aware message splitter.
 * Splits at paragraph boundaries (double newlines) to keep cards intact,
 * falls back to newline-based splitting for oversized single blocks.
 */
function splitMessage(text: string, maxLen: number = MAX_MESSAGE_LENGTH): string[] {
  if (text.length <= maxLen) return [text];
  const blocks = parseBlocks(text);
  const chunks: string[] = [];
  let current = '';

  for (const block of blocks) {
    // Can this block fit into the current chunk?
    if (current.length === 0) {
      if (block.length <= maxLen) {
        current = block;
      } else {
        chunks.push(...splitByNewline(block, maxLen));
      }
    } else if (current.length + 2 + block.length <= maxLen) {
      current += '\n\n' + block;
    } else {
      // Current chunk is complete, start a new one
      chunks.push(current);
      if (block.length <= maxLen) {
        current = block;
      } else {
        chunks.push(...splitByNewline(block, maxLen));
        current = '';
      }
    }
  }
  if (current) chunks.push(current);
  return chunks;
}

function promptUser(question: string, defaultValue?: string): Promise<string> {
  return new Promise((resolve) => {
    const rl = createInterface({ input: process.stdin, output: process.stdout });
    const display = defaultValue ? `${question} [${defaultValue}]: ` : `${question}: `;
    rl.question(display, (answer) => {
      rl.close();
      resolve(answer.trim() || defaultValue || '');
    });
  });
}

/** Open a file using the platform's default application (secure: uses spawnSync) */
function openFile(filePath: string): void {
  const platform = process.platform;
  let cmd: string;
  let args: string[];

  if (platform === 'darwin') {
    cmd = 'open';
    args = [filePath];
  } else if (platform === 'win32') {
    cmd = 'cmd';
    args = ['/c', 'start', '', filePath];
  } else {
    // Linux: try xdg-open
    cmd = 'xdg-open';
    args = [filePath];
  }

  const result = spawnSync(cmd, args, { stdio: 'ignore' });
  if (result.error) {
    logger.warn('Failed to open file', { cmd, filePath, error: result.error.message });
  }
}

// ---------------------------------------------------------------------------
// Setup
// ---------------------------------------------------------------------------

async function runSetup(): Promise<void> {
  mkdirSync(DATA_DIR, { recursive: true });
  const QR_PATH = join(DATA_DIR, 'qrcode.png');

  console.log('正在设置...\n');

  // Loop: generate QR → display → poll for scan → handle expiry → repeat
  while (true) {
    const { qrcodeUrl, qrcodeId } = await startQrLogin();

    const isHeadlessLinux = process.platform === 'linux' &&
      !process.env.DISPLAY && !process.env.WAYLAND_DISPLAY;

    if (isHeadlessLinux) {
      // Headless Linux: display QR in terminal using qrcode-terminal
      try {
        const qrcodeTerminal = await import('qrcode-terminal');
        console.log('请用微信扫描下方二维码：\n');
        qrcodeTerminal.default.generate(qrcodeUrl, { small: true });
        console.log();
        console.log('二维码链接：', qrcodeUrl);
        console.log();
      } catch {
        logger.warn('qrcode-terminal not available, falling back to URL');
        console.log('无法在终端显示二维码，请访问链接：');
        console.log(qrcodeUrl);
        console.log();
      }
    } else {
      // macOS / Windows / GUI Linux: generate QR PNG and open with system viewer
      const QRCode = await import('qrcode');
      const pngData = await QRCode.toBuffer(qrcodeUrl, { type: 'png', width: 400, margin: 2 });
      writeFileSync(QR_PATH, pngData);

      openFile(QR_PATH);
      console.log('已打开二维码图片，请用微信扫描：');
      console.log(`图片路径: ${QR_PATH}\n`);
    }

    console.log('等待扫码绑定...');

    try {
      await waitForQrScan(qrcodeId);
      console.log('✅ 绑定成功!');
      break;
    } catch (err: any) {
      if (err.message?.includes('expired')) {
        console.log('⚠️ 二维码已过期，正在刷新...\n');
        continue;
      }
      throw err;
    }
  }

  // Clean up QR image
  try { unlinkSync(QR_PATH); } catch {
    logger.warn('Failed to clean up QR image', { path: QR_PATH });
  }

  const workingDir = await promptUser('请输入工作目录', join(homedir(), 'Documents', 'ClaudeCode'));
  const config = loadConfig();
  config.workingDirectory = workingDir;
  saveConfig(config);

  console.log('运行 npm run daemon -- start 启动服务');
}

// ---------------------------------------------------------------------------
// Daemon
// ---------------------------------------------------------------------------

async function runDaemon(): Promise<void> {
  const config = loadConfig();
  const account = loadLatestAccount();

  if (!account) {
    console.error('未找到账号，请先运行 node dist/main.js setup');
    process.exit(1);
  }

  const api = new WeChatApi(account.botToken, account.baseUrl);
  const sessionStore = createSessionStore();
  const session: Session = sessionStore.load(account.accountId);

  // Fix: backfill session workingDirectory from config if it's still the default process.cwd()
  if (config.workingDirectory && session.workingDirectory === process.cwd()) {
    session.workingDirectory = config.workingDirectory;
    sessionStore.save(account.accountId, session);
  }

  // Fix: reset stale non-idle state on startup (e.g. after crash)
  if (session.state !== 'idle') {
    logger.warn('Resetting stale session state on startup', { state: session.state });
    session.state = 'idle';
    sessionStore.save(account.accountId, session);
  }

  const sender = createSender(api, account.accountId);
  const sharedCtx = { lastContextToken: '' };
  const activeControllers = new Map<string, AbortController>();

  // -- Message queue for serial processing --
  const messageQueue: WeixinMessage[] = [];
  let processingQueue = false;

  async function drainQueue(): Promise<void> {
    if (processingQueue) return;
    processingQueue = true;
    while (messageQueue.length > 0) {
      const msg = messageQueue.shift()!;
      await handleMessage(msg, account!, session, sessionStore, sender, config, sharedCtx, activeControllers, messageQueue);
    }
    processingQueue = false;
  }

  // -- Wire the monitor callbacks --

  /** Force-stop the active query and clear the queue. Returns what was stopped. */
  function forceStop(reason: string): { stopped: boolean; queued: number } {
    const ctrl = activeControllers.get(account!.accountId);
    const wasProcessing = session.state === 'processing' || !!ctrl;
    if (ctrl) {
      ctrl.abort();
      activeControllers.delete(account!.accountId);
    }
    const queued = messageQueue.length;
    messageQueue.length = 0;
    session.state = 'idle';
    sessionStore.save(account!.accountId, session);
    logger.info('Force stop requested', { reason, wasProcessing, queued });
    return { stopped: wasProcessing, queued };
  }

  // Dashboard actions are durable JSON tasks. Convert them into the same
  // serial queue used by WeChat messages, so dashboard buttons execute real
  // Claude work instead of merely copying a prompt to the clipboard.
  const dashboardTaskTimer = setInterval(() => {
    try {
      const targetPath = join(DATA_DIR, 'deskmon-target.json');
      if (!existsSync(targetPath)) return;
      const target = JSON.parse(readFileSync(targetPath, 'utf8')) as {
        userId?: string;
        contextToken?: string;
        updatedAt?: number;
      };
      if (!target.userId || !target.contextToken) return;
      const inboxDir = join(DATA_DIR, 'inbox');
      const processedDir = join(inboxDir, 'processed');
      mkdirSync(processedDir, { recursive: true });
      const files = readdirSync(inboxDir)
        .filter((name) => name.startsWith('dashboard_task_') && name.endsWith('.json'))
        .sort();
      for (const name of files) {
        const source = join(inboxDir, name);
        let task: { type?: string; prompt?: string };
        try {
          task = JSON.parse(readFileSync(source, 'utf8'));
        } catch (err) {
          logger.warn('Dashboard task ignored: invalid JSON', { name, error: String(err) });
          renameSync(source, join(processedDir, `${name}.invalid`));
          continue;
        }
        if (task.type !== 'dashboard_task' || !task.prompt?.trim()) {
          renameSync(source, join(processedDir, `${name}.invalid`));
          continue;
        }
        // Move before enqueueing: a daemon restart cannot execute the same
        // dashboard click twice after the queue has accepted it.
        renameSync(source, join(processedDir, name));
        messageQueue.push({
          message_type: MessageType.USER,
          from_user_id: target.userId,
          context_token: target.contextToken,
          item_list: [{
            type: MessageItemType.TEXT,
            text_item: { text: task.prompt.trim() },
          }],
        });
        logger.info('Dashboard task queued', { name });
      }
      if (files.length > 0) void drainQueue();
    } catch (err) {
      logger.warn('Dashboard task watcher failed', { error: err instanceof Error ? err.message : String(err) });
    }
  }, 1500);

  // Local control server: always responsive even while a query is running.
  const CONTROL_PORT = Number(process.env.BRIDGE_CONTROL_PORT || 8788);
  const controlServer = createServer((req, res) => {
    res.setHeader('Access-Control-Allow-Origin', '*');
    res.setHeader('Content-Type', 'application/json; charset=utf-8');
    const url = (req.url || '').split('?')[0];
    if (url === '/status') {
      res.end(JSON.stringify({
        state: session.state,
        processing: activeControllers.has(account!.accountId),
        queued: messageQueue.length,
      }));
      return;
    }
    if (url === '/stop') {
      const result = forceStop('control-api');
      res.end(JSON.stringify({ ok: true, ...result }));
      return;
    }
    res.statusCode = 404;
    res.end(JSON.stringify({ ok: false, error: 'not found' }));
  });
  controlServer.listen(CONTROL_PORT, '127.0.0.1', () => {
    logger.info('Control server listening', { port: CONTROL_PORT });
  });
  controlServer.on('error', (err) => {
    logger.warn('Control server failed to start', { error: String(err) });
  });

  /** Handle priority commands (/stop, /clear, Chinese stop aliases) immediately, bypassing the serial queue. */
  function handlePriorityCommand(msg: WeixinMessage): boolean {
    if (msg.message_type !== MessageType.USER || !msg.item_list) return false;
    const text = extractTextFromItems(msg.item_list).trim();
    const lower = text.toLowerCase();
    const stopAliases = ['停止', '强制停止', '停', '停止任务', '取消任务', '别做了', '停一下', 'stop'];
    const isStop = text.startsWith('/stop') || stopAliases.includes(lower);
    const isClear = text.startsWith('/clear');
    if (!isStop && !isClear) return false;

    if (isStop) {
      const result = forceStop('wechat-command');
      const reply = result.stopped
        ? `⏹ 已强制停止当前任务${result.queued ? `，清空 ${result.queued} 条排队消息` : ''}。`
        : '当前没有运行中的任务。';
      sender.sendText(msg.from_user_id!, msg.context_token ?? '', reply).catch(() => {});
      return true;
    }

    // /clear
    if (session.state === 'processing') {
      forceStop('wechat-clear');
    }
    return true;
  }

  const callbacks: MonitorCallbacks = {
    onMessage: async (msg: WeixinMessage) => {
      if (handlePriorityCommand(msg)) return;
      messageQueue.push(msg);
      drainQueue();
    },
    onSessionExpired: () => {
      logger.warn('Session expired, will keep retrying...');
      console.error('⚠️ 微信会话已过期，请重新运行 setup 扫码绑定');
    },
  };

  const monitor = createMonitor(api, callbacks);

  // -- Graceful shutdown --

  function shutdown(): void {
    logger.info('Shutting down...');
    clearInterval(dashboardTaskTimer);
    monitor.stop();
    try { controlServer.close(); } catch { /* ignore */ }
    process.exit(0);
  }

  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);

  logger.info('Daemon started', { accountId: account.accountId });
  console.log(`已启动 (账号: ${account.accountId})`);

  await monitor.run();
}

// ---------------------------------------------------------------------------
// Message handling
// ---------------------------------------------------------------------------

async function handleMessage(
  msg: WeixinMessage,
  account: AccountData,
  session: Session,
  sessionStore: ReturnType<typeof createSessionStore>,
  sender: ReturnType<typeof createSender>,
  config: ReturnType<typeof loadConfig>,
  sharedCtx: { lastContextToken: string },
  activeControllers: Map<string, AbortController>,
  messageQueue: WeixinMessage[],
): Promise<void> {
  // Filter: only user messages with required fields
  if (msg.message_type !== MessageType.USER) return;
  if (!msg.from_user_id || !msg.item_list) return;
  if (account.userId && msg.from_user_id !== account.userId) return;

  const contextToken = msg.context_token ?? '';
  const fromUserId = msg.from_user_id;
  sharedCtx.lastContextToken = contextToken;

  // Flush any pending messages from prior rate-limit windows. User's new
  // message brings a fresh context_token, which resets the iLink 11-msg quota.
  await flushPending(account.accountId, fromUserId, contextToken, sender);

  // Extract text from items
  const userText = extractTextFromItems(msg.item_list);
  const imageItem = extractFirstImageUrl(msg.item_list);
  const fileItem = extractFirstFileItem(msg.item_list);

  // deskmon: persist the latest reply target and incoming text for the local
  // desktop monitor (proactive alerts + acknowledgement of lock countdowns).
  try {
    writeFileSync(
      join(DATA_DIR, 'deskmon-target.json'),
      JSON.stringify({ userId: fromUserId, contextToken, updatedAt: Date.now() }),
      'utf8',
    );
    appendFileSync(
      join(DATA_DIR, 'deskmon-inbox.jsonl'),
      JSON.stringify({ ts: Date.now(), userId: fromUserId, text: userText || '[非文字消息]' }) + '\n',
      'utf8',
    );
  } catch (err) {
    logger.warn('deskmon context write failed', { err: err instanceof Error ? err.message : String(err) });
  }

  // Drop non-command messages while processing (priority commands already handled upstream)
  if (session.state === 'processing' && !userText.startsWith('/')) {
    return;
  }

  // -- Command routing --

  if (userText.startsWith('/')) {
    const updateSession = (partial: Partial<Session>) => {
      Object.assign(session, partial);
      sessionStore.save(account.accountId, session);
    };

    const ctx: CommandContext = {
      accountId: account.accountId,
      session,
      updateSession,
      clearSession: () => sessionStore.clear(account.accountId),
      getChatHistoryText: (limit?: number) => sessionStore.getChatHistoryText(session, limit),
      text: userText,
    };

    const result: CommandResult = routeCommand(ctx);

    if (result.handled && result.reply) {
      await sender.sendText(fromUserId, contextToken, result.reply);
      return;
    }

    if (result.handled && result.claudePrompt) {
      await sendToClaude(
        result.claudePrompt, imageItem, fileItem, fromUserId, contextToken,
        account, session, sessionStore, sender, config, activeControllers,
      );
      return;
    }

    if (result.handled && result.sendFile) {
      await sender.sendFile(fromUserId, contextToken, result.sendFile);
      return;
    }

    if (result.handled) return;

    // Not handled, treat as normal message (fall through)
  }

  // -- Normal message -> Claude --

  if (!userText && !imageItem && !fileItem) {
    await sender.sendText(fromUserId, contextToken, '暂不支持此类型消息，请发送文字、语音、图片或文件');
    return;
  }

  await sendToClaude(
    userText, imageItem, fileItem, fromUserId, contextToken,
    account, session, sessionStore, sender, config, activeControllers,
  );
}

function extractTextFromItems(items: NonNullable<WeixinMessage['item_list']>): string {
  return items.map((item) => {
    const quotePrefix = extractQuotePrefix(item);
    const text = extractText(item);
    return quotePrefix + text;
  }).filter(Boolean).join('\n');
}

/**
 * Drain the pending message queue (messages that couldn't be delivered in a
 * prior rate-limit window). Called whenever a fresh user message arrives with
 * a new context_token. Each flush attempt stops at the first failure —
 * remaining items stay queued for the next user message.
 */
async function flushPending(
  accountId: string,
  toUserId: string,
  contextToken: string,
  sender: ReturnType<typeof createSender>,
): Promise<void> {
  const queue = loadPendingQueue(accountId);
  if (queue.length === 0) return;

  logger.info('Flushing pending queue', { accountId, pending: queue.length });
  const stillPending: PendingItem[] = [];

  for (const item of queue) {
    try {
      const chunks = splitMessage(item.text);
      for (const chunk of chunks) {
        await sender.sendText(toUserId, contextToken, chunk);
      }
    } catch (err) {
      logger.warn('Flush stopped at rate-limit, keeping remaining items queued', {
        accountId,
        flushed: queue.length - stillPending.length - 1,
        remaining: stillPending.length + 1,
        error: err instanceof Error ? err.message : String(err),
      });
      stillPending.push(item);
    }
  }

  savePendingQueue(accountId, stillPending);

  if (stillPending.length > 0 && stillPending.length === queue.length) {
    // Nothing got flushed this round — nudge the user.
    await sender
      .sendText(toUserId, contextToken, `⏳ 还有 ${stillPending.length} 条暂存消息未能推送，再发任意消息我会继续补发。`)
      .catch(() => {});
  }
}

async function sendToClaude(
  userText: string,
  imageItem: ReturnType<typeof extractFirstImageUrl>,
  fileItem: ReturnType<typeof extractFirstFileItem>,
  fromUserId: string,
  contextToken: string,
  account: AccountData,
  session: Session,
  sessionStore: ReturnType<typeof createSessionStore>,
  sender: ReturnType<typeof createSender>,
  config: ReturnType<typeof loadConfig>,
  activeControllers: Map<string, AbortController>,
): Promise<void> {
  // Set state to processing
  session.state = 'processing';
  sessionStore.save(account.accountId, session);

  // Initialize stream output file for dashboard
  const streamHeader = `🟢 处理中...\n用户: ${userText || '(图片)'}\n\n`;
  writeFileSync(STREAM_OUTPUT_FILE, streamHeader, 'utf-8');

  // Create abort controller for this query so it can be cancelled by new messages
  const abortController = new AbortController();
  activeControllers.set(account.accountId, abortController);

  // Flush timer for streaming text to WeChat during query (declared here for finally cleanup)
  let flushTimer: ReturnType<typeof setInterval> | undefined;

  // Record user message in chat history
  sessionStore.addChatMessage(session, 'user', userText || '(图片)');

  // Start typing indicator (keepalive until stopTyping is called)
  const stopTyping = sender.startTyping(fromUserId, contextToken);

  let streamContent = ''; // complete accumulated text for dashboard (out here for finally access)

  try {
    // Download image if present → preprocess with vision model
    let images: QueryOptions['images'];
    let visionDescription: string | null = null;
    if (imageItem) {
      const base64DataUri = await downloadImage(imageItem);
      if (base64DataUri) {
        const matches = base64DataUri.match(/^data:([^;]+);base64,(.+)$/);
        if (matches) {
          // Save image to temp file for vision API
          const tempDir = join(DATA_DIR, 'temp');
          mkdirSync(tempDir, { recursive: true });
          const ext = matches[1].split('/')[1] || 'png';
          const tempPath = join(tempDir, `wx-img-${Date.now()}.${ext}`);
          writeFileSync(tempPath, Buffer.from(matches[2], 'base64'));
          logger.info('Image saved for vision preprocessing', { path: tempPath, size: Buffer.byteLength(matches[2], 'base64') });

          // 归档用户发来的图片（永久保留，不随临时文件清理）
          try {
            const inboxDir = join(DATA_DIR, 'inbox', new Date().toISOString().slice(0, 10));
            mkdirSync(inboxDir, { recursive: true });
            const archivePath = join(inboxDir, `wx-img-${Date.now()}.${ext}`);
            copyFileSync(tempPath, archivePath);
            logger.info('Image archived for user', { path: archivePath });
          } catch (err) {
            logger.warn('Failed to archive user image', { error: String(err) });
          }

          // Call vision model to describe the image
          visionDescription = await analyzeImage(tempPath, userText || '');
          if (visionDescription) {
            logger.info('Vision preprocessing successful', { descLength: visionDescription.length });
          }

          // Clean up temp file
          try { unlinkSync(tempPath); } catch {}

          // Also pass inline as fallback (DeepSeek may or may not use it)
          images = [
            {
              type: 'image',
              source: {
                type: 'base64',
                media_type: matches[1],
                data: matches[2],
              },
            },
          ];
        }
      }
    }

    // Download file if present
    let prompt = userText || (imageItem ? '请分析这张图片' : '');
    if (fileItem) {
      const filePath = await downloadFile(fileItem);
      if (filePath) {
        const fileName = fileItem.file_item?.file_name || basename(filePath);
        // 归档用户发来的文件（永久保留）
        try {
          const inboxDir = join(DATA_DIR, 'inbox', new Date().toISOString().slice(0, 10));
          mkdirSync(inboxDir, { recursive: true });
          const archivePath = join(inboxDir, `${Date.now()}-${fileName}`);
          copyFileSync(filePath, archivePath);
          logger.info('File archived for user', { path: archivePath });
        } catch (err) {
          logger.warn('Failed to archive user file', { error: String(err) });
        }
        prompt = userText
          ? `${userText}\n\n用户发送了文件: ${fileName}\n文件已保存到: ${filePath}\n请先读取这个文件再回答。`
          : `用户发送了文件: ${fileName}\n文件已保存到: ${filePath}\n请读取这个文件并总结其内容。`;
      }
    }

    // Prepend vision analysis result to prompt
    if (visionDescription) {
      prompt = `[用户发送了一张图片，视觉模型已分析，以下是图片描述]\n\n${visionDescription}\n\n---\n用户的问题: ${prompt}`;
    }

    let anySent = false;
    let lastSentTime = Date.now();
    let pendingRetry: { text: string; role: 'interstitial' | 'final' } | null = null;

    // Serial promise chain — each emit appends to the chain, no flags needed
    let flushChain: Promise<void> = Promise.resolve();

    function emitText(text: string, role: 'interstitial' | 'final'): void {
      if (!text.trim()) return;

      // 若上一次发送失败留下了 pendingRetry，先用它原本的 role 单独补发，
      // 不要和当前 role 的文本合并（避免 interstitial 内容混进 final 答案）。
      if (pendingRetry) {
        const stuck = pendingRetry;
        pendingRetry = null;
        scheduleSend(stuck.text, stuck.role);
      }

      scheduleSend(text, role);
    }

    function scheduleSend(text: string, role: 'interstitial' | 'final'): void {
      if (!text.trim()) return;
      flushChain = flushChain.then(async () => {
        const chunks = splitMessage(text);
        for (let i = 0; i < chunks.length; i++) {
          try {
            await sender.sendText(fromUserId, contextToken, chunks[i]);
          } catch (err) {
            pendingRetry = { text: chunks.slice(i).join('\n\n'), role };
            logger.warn('emitText send failed, content retained for retry', {
              role,
              error: err instanceof Error ? err.message : String(err),
              retainedChunks: chunks.length - i,
            });
            return;
          }
        }
        anySent = true;
        lastSentTime = Date.now();
      });
    }

    const router = new TurnRouter((msg) => emitText(filterToolNoise(msg.text), msg.role));

    // Safety net: send keepalive if nothing was sent for 5 minutes
    const SILENCE_WARNING_MS = 5 * 60 * 1000;
    const SILENCE_MESSAGES = [
      '我还在处理中，这个问题有点复杂，请再稍等一下',
      '正在努力干活中，马上就有结果了，请稍等片刻',
      '有点复杂正在处理，再给我一点时间，很快就好',
      '快好了别着急，正在收尾阶段，马上给你回复',
      '还在跑呢，任务量比较大，不过马上就能出结果了',
      '任务比想象的复杂一些，再等等我，正在全力处理',
      '正在处理中，进展顺利，再等一会儿就好',
      '还没完不过已经快了，再给我一分钟就能搞定',
      '我在认真思考这个问题，请再稍等一会儿',
      '稍微有点棘手，不过已经快解决了，再等我一下',
    ];
    flushTimer = setInterval(() => {
      if (Date.now() - lastSentTime > SILENCE_WARNING_MS) {
        const msg = SILENCE_MESSAGES[Math.floor(Math.random() * SILENCE_MESSAGES.length)];
        sender.sendText(fromUserId, contextToken, msg).catch(() => {});
        lastSentTime = Date.now();
      }
      // Update stream output file for dashboard
      if (streamContent) {
        try { writeFileSync(STREAM_OUTPUT_FILE, `🟢 处理中...\n用户: ${userText || '(图片)'}\n\n${streamContent}`, 'utf-8'); } catch {}
      }
    }, 2000);

    const queryOptions: QueryOptions = {
      prompt,
      cwd: (session.workingDirectory || config.workingDirectory).replace(/^~/, homedir()),
      resume: session.sdkSessionId,
      model: session.model,
      systemPrompt: [
        '你正在通过微信与用户对话，不是在终端里。不要让用户去终端操作。如果用户需要文件，直接输出文件地址就行，会自动识别解析推送文件到用户的微信中。',
        config.systemPrompt,
      ].filter(Boolean).join('\n'),
      abortController,
      images,
      onText: (delta: string) => {
        streamContent += delta;
        router.onText(delta);
      },
      onTurnEnd: (stopReason: string) => {
        router.onTurnEnd(stopReason);
      },
    };

    let result = await claudeQuery(queryOptions);

    // A persisted SDK session can occasionally be invalid after the CLI restarts.
    if (result.error && queryOptions.resume) {
      logger.warn('Resume failed, retrying without resume', { error: result.error, sessionId: queryOptions.resume });
      queryOptions.resume = undefined;
      session.sdkSessionId = undefined;
      sessionStore.save(account.accountId, session);
      const retryResult = await claudeQuery(queryOptions);
      Object.assign(result, retryResult);
    }

    // Windows can intermittently fail to initialize the Claude CLI (0xC0000142).
    // Retry only before any content is produced so users do not receive duplicates.
    const isTransientStartupFailure = (error?: string) =>
      !!error && /claude exited with code (?:3221225794|5)\b|Failed to spawn claude/i.test(error);

    for (const delayMs of [2_000, 5_000]) {
      if (result.text || !isTransientStartupFailure(result.error)) break;
      logger.warn('Transient Claude CLI startup failure, retrying', { error: result.error, delayMs });
      await new Promise((resolve) => setTimeout(resolve, delayMs));
      queryOptions.resume = undefined;
      session.sdkSessionId = undefined;
      sessionStore.save(account.accountId, session);
      result = await claudeQuery(queryOptions);
    }

    // Stop periodic flush, drain router (final 先于 interstitial), wait for queued sends
    clearInterval(flushTimer);
    router.drain();
    await flushChain;

    // 兜底重试：drain() 的最后一次发送若失败，pendingRetry 会卡住没有下一个 emit 接力。
    // 这里做有上限的终态重试，避免静默丢内容（commit d6d7d62 的 "never silently drop" 保证）。
    const MAX_TERMINAL_ATTEMPTS = 3;
    let terminalAttempt = 0;
    while (pendingRetry && terminalAttempt < MAX_TERMINAL_ATTEMPTS) {
      const stuck: { text: string; role: 'interstitial' | 'final' } = pendingRetry;
      pendingRetry = null;
      terminalAttempt++;
      const delayMs = terminalAttempt * 5_000;  // 5s, 10s, 15s
      logger.warn(`terminal retry ${terminalAttempt}/${MAX_TERMINAL_ATTEMPTS} for stranded content`, {
        role: stuck.role,
        delayMs,
        textLength: stuck.text.length,
      });
      await new Promise(r => setTimeout(r, delayMs));

      const chunks = splitMessage(stuck.text);
      let failed = false;
      for (let i = 0; i < chunks.length; i++) {
        try {
          await sender.sendText(fromUserId, contextToken, chunks[i]);
          anySent = true;
          lastSentTime = Date.now();
        } catch (err) {
          pendingRetry = { text: chunks.slice(i).join('\n\n'), role: stuck.role };
          logger.warn('terminal retry failed', {
            attempt: terminalAttempt,
            error: err instanceof Error ? err.message : String(err),
          });
          failed = true;
          break;
        }
      }
      if (!failed) break;
    }

    if (pendingRetry) {
      // Park the stranded content to the pending queue. It will be flushed
      // automatically when the user's next message brings a fresh context_token
      // (which resets the iLink 11-msg quota).
      const queue = loadPendingQueue(account.accountId);
      queue.push({
        text: pendingRetry.text,
        role: pendingRetry.role,
        queuedAt: Date.now(),
      });
      savePendingQueue(account.accountId, queue);
      logger.warn('content parked to pending queue', {
        role: pendingRetry.role,
        textLength: pendingRetry.text.length,
        queueSize: queue.length,
      });
      await sender
        .sendText(fromUserId, contextToken, '⏳ 部分内容因微信单次推送上限暂存，下次你回复任意消息时自动补发。')
        .catch(() => {});
      pendingRetry = null;
    }

    // Send result back to WeChat
    if (result.text) {
      if (result.error) {
        logger.warn('Claude query had error but returned text, using text', { error: result.error });
      }
      sessionStore.addChatMessage(session, 'assistant', result.text);
      // If nothing was streamed at all (e.g. streaming not supported), send full text now
      if (!anySent) {
        const chunks = splitMessage(result.text);
        for (const chunk of chunks) {
          await sender.sendText(fromUserId, contextToken, chunk);
        }
      }
    } else if (result.error) {
      logger.error('Claude query error', { error: result.error });
      await sender.sendText(fromUserId, contextToken, 'Claude 处理请求时出错，请稍后重试。');
    } else if (!anySent) {
      await sender.sendText(fromUserId, contextToken, 'Claude 无返回内容（可能因权限被拒而终止）');
    }

    // Update session with new SDK session ID
    session.sdkSessionId = result.sessionId || undefined;
    session.state = 'idle';
    sessionStore.save(account.accountId, session);

    // Auto-push deliverable files mentioned in Claude's response
    if (result.text) {
      const cwd = (session.workingDirectory || config.workingDirectory).replace(/^~/, homedir());
      const detectedPaths = extractFilePathsFromText(result.text, cwd);
      const { existsSync } = await import('node:fs');
      const { extname } = await import('node:path');
      const pushable = detectedPaths.filter(f => {
        const ext = extname(f).toLowerCase();
        return AUTO_PUSH_EXTENSIONS.has(ext) && existsSync(f);
      });
      if (pushable.length > 0) {
        const failedFiles: string[] = [];
        for (const filePath of pushable) {
          try {
            await sender.sendFile(fromUserId, contextToken, filePath);
          } catch {
            failedFiles.push(filePath);
          }
        }
        if (failedFiles.length > 0) {
          // Server-side rate limit requires longer cooldown (observed ret:-2 even after 9s backoff)
          for (let attempt = 0; attempt < 3; attempt++) {
            const delay = (attempt + 1) * 15_000;
            logger.warn(`Rate-limited, retrying ${failedFiles.length} file(s) in ${delay / 1000}s (attempt ${attempt + 1}/3)`);
            await new Promise(r => setTimeout(r, delay));
            const stillFailed: string[] = [];
            for (const filePath of failedFiles) {
              try {
                await sender.sendFile(fromUserId, contextToken, filePath);
              } catch {
                stillFailed.push(filePath);
              }
            }
            if (stillFailed.length === 0) break;
            failedFiles.length = 0;
            failedFiles.push(...stillFailed);
          }
          if (failedFiles.length > 0) {
            logger.error('File delivery failed after all retries', { files: failedFiles });
            await sender.sendText(fromUserId, contextToken, `文件推送失败（服务端限频），请稍后重试。`).catch(() => {});
          }
        }
      }
    }
  } catch (err) {
    const isAbort = err instanceof Error && (err.name === 'AbortError' || err.message.includes('abort'));
    if (isAbort) {
      // Query was cancelled by a new incoming message — exit silently
      logger.info('Claude query aborted by new message');
    } else {
      const errorMsg = err instanceof Error ? err.message : String(err);
      logger.error('Error in sendToClaude', { error: errorMsg });
      // 网络中断时这条错误提示本身也可能发送失败，别让它冒泡成 unhandled rejection
      await sender.sendText(fromUserId, contextToken, '处理消息时出错，请稍后重试。').catch(() => {});
    }
    session.state = 'idle';
    sessionStore.save(account.accountId, session);
  } finally {
    clearInterval(flushTimer);
    stopTyping();
    // Clean up the abort controller if it's still ours
    if (activeControllers.get(account.accountId) === abortController) {
      activeControllers.delete(account.accountId);
    }
    // Update stream file with completion marker, then clear after delay
    if (streamContent) {
      try { writeFileSync(STREAM_OUTPUT_FILE, `✅ 已完成 (${new Date().toLocaleTimeString('zh-CN')})\n\n${streamContent}`, 'utf-8'); } catch {}
    } else {
      try { writeFileSync(STREAM_OUTPUT_FILE, '⏳ 等待新消息...\n', 'utf-8'); } catch {}
    }
    // Clear stream file after 30s so dashboard shows "idle" state
    setTimeout(() => {
      try { writeFileSync(STREAM_OUTPUT_FILE, '⏳ 等待新消息...\n\n在微信中发送消息给 Bot，这里会实时显示生成内容。', 'utf-8'); } catch {}
    }, 30000);
  }
}

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------

const command = process.argv[2];

if (command === 'setup') {
  runSetup().catch((err) => {
    logger.error('Setup failed', { error: err instanceof Error ? err.message : String(err) });
    console.error('设置失败:', err);
    process.exit(1);
  });
} else {
  // 'start' or no argument
  runDaemon().catch((err) => {
    logger.error('Daemon start failed', { error: err instanceof Error ? err.message : String(err) });
    console.error('启动失败:', err);
    process.exit(1);
  });
}
