/**
 * User-facing text for the bot.
 *
 * Selected once at load from `BOT_LOCALE` (`en` by default; `pt-BR` is shipped
 * here). `ERROR_REPLY_TEXT` still overrides just the error reply, so an
 * installation can keep its own wording without a locale. With both unset the
 * strings are exactly the ones this repo always used.
 *
 * Keep this file pure and dependency-free: the copies in the three clients are
 * meant to stay identical.
 */

export type BotLocale = 'en' | 'pt-BR';

export interface CommandMenuEntry {
  command: string;
  description: string;
}

interface Catalog {
  lateReplyNotice: string;
  errorReply: string;
  defaultImagePrompt: string;
  defaultDocumentPrompt: string;
  pdfOnly: string;
  imageProcessFailed: string;
  chatPdfTooLarge: (mb: number) => string;
  locationLabel: string;
  partialDelivery: string;
  telegramImageTooLarge: string;
  imageDownloadFailed: string;
  telegramAudioTooLarge: string;
  audioDownloadFailed: string;
  transcriptionFailed: string;
  telegramPdfTooLarge: string;
  fileDownloadFailed: string;
  linkPrivateOnly: string;
  linkShareButton: string;
  linkInstructions: string;
  linkFailed: string;
  commandMenu: readonly CommandMenuEntry[];
}

const en: Catalog = {
  lateReplyNotice:
    "This is taking longer than usual. I'll send the answer here as soon as it's ready.",
  errorReply: 'Sorry, I encountered an error processing your message. Please try again.',
  defaultImagePrompt: 'Please describe and analyze this image',
  defaultDocumentPrompt: 'I have uploaded a document for you to analyze',
  pdfOnly: 'Sorry, I can only process PDF documents. Please send a PDF file.',
  imageProcessFailed: 'Sorry, I could not process that image. Please try sending it again.',
  chatPdfTooLarge: (mb) =>
    `Sorry, that PDF is larger than the ${mb} MB limit for documents in a chat. ` +
    'Please send a smaller file, or just the part that matters.',
  locationLabel: 'Location',
  partialDelivery: '⚠️ I could not send the rest of the reply. Could you ask again?',
  telegramImageTooLarge:
    "Sorry, that image is larger than Telegram's 20 MB bot download limit. " +
    'Please send a smaller file.',
  imageDownloadFailed: "Sorry, I couldn't download that image. Please try again.",
  telegramAudioTooLarge:
    "Sorry, that voice message is larger than Telegram's 20 MB bot download limit. " +
    'Please send a shorter clip.',
  audioDownloadFailed: "Sorry, I couldn't download that voice message. Please try again.",
  transcriptionFailed: "Sorry, I couldn't transcribe that voice message. Please try again.",
  telegramPdfTooLarge:
    "Sorry, that PDF is larger than Telegram's 20 MB bot download limit. " +
    'Please send a smaller file.',
  fileDownloadFailed: "Sorry, I couldn't download that file. Please try again.",
  linkPrivateOnly: 'Account linking only works in a private chat. Message me directly to link.',
  linkShareButton: '📱 Share my phone number',
  linkInstructions:
    'To share memory with your WhatsApp conversation, share your phone number ' +
    'with the button below. It must be the same number you use on WhatsApp.\n\n' +
    "If you'd rather not share it, send `/link` on WhatsApp to get a code and " +
    'enter it here with `/link <code>`.\n\n' +
    'Note: your conversation history here on Telegram will be discarded when the ' +
    'accounts are linked.',
  linkFailed: "I couldn't link your accounts right now. Please try again later.",
  commandMenu: [
    { command: 'start', description: 'Start and link your WhatsApp account' },
    { command: 'settings', description: 'See your current settings' },
    { command: 'tts', description: 'Turn voice replies on or off' },
    { command: 'stt', description: 'Set the transcription language for audio' },
    { command: 'memories', description: 'View or delete saved memories' },
    { command: 'clean', description: 'Clear this conversation history' },
    { command: 'link', description: 'Link this account to your WhatsApp account' },
    { command: 'unlink', description: 'Unlink your accounts' },
    { command: 'help', description: 'See all available commands' },
  ],
};

const ptBR: Catalog = {
  lateReplyNotice:
    'Isso está demorando mais que o normal. Envio a resposta aqui assim que ficar pronta.',
  errorReply: 'Desculpe, ocorreu um erro ao processar sua mensagem. Por favor, tente novamente.',
  defaultImagePrompt: 'Por favor, descreva e analise esta imagem',
  defaultDocumentPrompt: 'Enviei um documento para você analisar',
  pdfOnly: 'Desculpe, no momento só consigo processar documentos PDF.',
  imageProcessFailed:
    'Desculpe, não consegui processar essa imagem. Por favor, tente enviá-la novamente.',
  chatPdfTooLarge: (mb) =>
    `Desculpe, esse PDF é maior que o limite de ${mb} MB para documentos na conversa. ` +
    'Envie um arquivo menor ou só o trecho que importa.',
  locationLabel: 'Localização',
  partialDelivery: '⚠️ Não consegui enviar o restante da resposta. Pode pedir de novo?',
  telegramImageTooLarge:
    'Desculpe, essa imagem ultrapassa o limite de 20 MB para download de bots do Telegram. ' +
    'Envie um arquivo menor.',
  imageDownloadFailed: 'Desculpe, não consegui baixar essa imagem. Por favor, tente novamente.',
  telegramAudioTooLarge:
    'Desculpe, esse áudio ultrapassa o limite de 20 MB para download de bots do Telegram. ' +
    'Envie um trecho mais curto.',
  audioDownloadFailed: 'Desculpe, não consegui baixar esse áudio. Por favor, tente novamente.',
  transcriptionFailed: 'Desculpe, não consegui transcrever esse áudio. Por favor, tente novamente.',
  telegramPdfTooLarge:
    'Desculpe, esse PDF ultrapassa o limite de 20 MB para download de bots do Telegram. ' +
    'Envie um arquivo menor.',
  fileDownloadFailed: 'Desculpe, não consegui baixar esse arquivo. Por favor, tente novamente.',
  linkPrivateOnly:
    'A vinculação de contas só funciona em conversa privada. Me chame no privado para vincular.',
  linkShareButton: '📱 Compartilhar meu número',
  linkInstructions:
    'Para usar a mesma memória do seu WhatsApp aqui, compartilhe o seu número ' +
    'de telefone no botão abaixo.\n\n' +
    'Se preferir não compartilhar, envie `/link` no WhatsApp para receber um ' +
    'código e informe-o aqui com `/link <código>`.\n\n' +
    'Atenção: o histórico desta conversa no Telegram será descartado ao vincular.',
  linkFailed: 'Não consegui vincular agora. Tente novamente mais tarde.',
  commandMenu: [
    { command: 'start', description: 'Começar e vincular sua conta do WhatsApp' },
    { command: 'settings', description: 'Ver suas configurações atuais' },
    { command: 'tts', description: 'Ativar/desativar respostas em voz' },
    { command: 'stt', description: 'Definir o idioma da transcrição de áudio' },
    { command: 'memories', description: 'Ver ou apagar as memórias salvas' },
    { command: 'clean', description: 'Apagar o histórico desta conversa' },
    { command: 'link', description: 'Vincular esta conta à sua conta do WhatsApp' },
    { command: 'unlink', description: 'Desvincular suas contas' },
    { command: 'help', description: 'Ver todos os comandos disponíveis' },
  ],
};

function selectLocale(): BotLocale {
  const raw = (process.env.BOT_LOCALE ?? '').trim().toLowerCase();
  if (raw === 'pt-br' || raw === 'pt_br' || raw === 'ptbr' || raw === 'pt') return 'pt-BR';
  return 'en';
}

let cached: Catalog | undefined;

function active(): Catalog {
  if (!cached) {
    const selected = selectLocale() === 'pt-BR' ? ptBR : en;
    cached = { ...selected, errorReply: process.env.ERROR_REPLY_TEXT || selected.errorReply };
  }
  return cached;
}

/**
 * Resolved lazily on first property access, so the value reflects `.env` that
 * the config module loads as a side effect — a module importing this before
 * `config.js` still sees the right locale.
 */
export const locale: Catalog = new Proxy({} as Catalog, {
  get: (_target, property) => Reflect.get(active(), property),
});

export function getBotLocale(): BotLocale {
  return selectLocale();
}
