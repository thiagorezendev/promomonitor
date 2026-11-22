import asyncio
import unittest

from telethon.tl import functions, types

from telethon.sessions import StringSession

from promo_monitor.telegram import ReadOnlyTelegramClient, ReadOnlyViolation, checar_somente_leitura

PEER = types.InputPeerChannel(channel_id=1, access_hash=2)
CANAL = types.InputChannel(channel_id=1, access_hash=2)


class TestSomenteLeitura(unittest.TestCase):
    def permitido(self, req):
        checar_somente_leitura(req)  # não pode lançar

    def bloqueado(self, req):
        with self.assertRaises(ReadOnlyViolation):
            checar_somente_leitura(req)

    def test_leitura_permitida(self):
        self.permitido(functions.messages.GetDialogsRequest(None, 0, types.InputPeerEmpty(), 100, 0))
        self.permitido(functions.messages.GetHistoryRequest(PEER, 0, None, 0, 100, 0, 0, 0))
        self.permitido(functions.channels.GetMessagesRequest(CANAL, [1]))
        self.permitido(functions.contacts.ResolveUsernameRequest("grupo"))
        self.permitido(functions.updates.GetStateRequest())
        self.permitido(functions.upload.GetFileRequest(types.InputPhotoFileLocation(1, 2, b"", "x"), 0, 1024))
        self.permitido(functions.users.GetUsersRequest([types.InputUserSelf()]))

    def test_login_permitido(self):
        self.permitido(functions.auth.SendCodeRequest("+5511999999999", 1, "a" * 32, types.CodeSettings()))
        self.permitido(functions.auth.SignInRequest("+5511999999999", "hash", "12345"))
        self.permitido(functions.account.GetPasswordRequest())
        self.permitido(functions.auth.LogOutRequest())

    def test_wrappers_de_protocolo(self):
        init = functions.InitConnectionRequest(
            1, "d", "s", "a", "pt", "", "pt", functions.help.GetConfigRequest()
        )
        self.permitido(functions.InvokeWithLayerRequest(1, init))
        envio = functions.InitConnectionRequest(
            1, "d", "s", "a", "pt", "", "pt", functions.messages.SendMessageRequest(PEER, "oi")
        )
        self.bloqueado(functions.InvokeWithLayerRequest(1, envio))

    def test_escrita_bloqueada(self):
        self.bloqueado(functions.messages.SendMessageRequest(PEER, "oi"))
        self.bloqueado(functions.messages.SendMediaRequest(PEER, types.InputMediaEmpty(), ""))
        self.bloqueado(functions.messages.ForwardMessagesRequest(PEER, [1], PEER))
        self.bloqueado(functions.messages.EditMessageRequest(PEER, 1, "x"))
        self.bloqueado(functions.messages.DeleteMessagesRequest([1]))
        self.bloqueado(functions.messages.SendReactionRequest(PEER, 1))
        self.bloqueado(functions.messages.ReadHistoryRequest(PEER, 1))
        self.bloqueado(functions.channels.ReadHistoryRequest(CANAL, 1))
        self.bloqueado(functions.channels.JoinChannelRequest(CANAL))
        self.bloqueado(functions.channels.LeaveChannelRequest(CANAL))
        self.bloqueado(functions.messages.ImportChatInviteRequest("hash"))
        self.bloqueado(functions.messages.GetBotCallbackAnswerRequest(PEER, 1))
        self.bloqueado(functions.auth.ResetAuthorizationsRequest())
        self.bloqueado(functions.upload.SaveFilePartRequest(1, 0, b""))
        self.bloqueado(functions.account.UpdateStatusRequest(offline=False))


class TestClienteBloqueia(unittest.TestCase):
    def test_envio_barrado_antes_da_rede(self):
        async def tentar():
            client = ReadOnlyTelegramClient(StringSession(), 1, "a" * 32, receive_updates=False)
            await client(functions.messages.SendMessageRequest(PEER, "oi"))

        with self.assertRaises(ReadOnlyViolation):
            asyncio.run(tentar())


if __name__ == "__main__":
    unittest.main()
