from ...protos.nodes_master.users import (
    users_pb2,
    users_pb2_grpc
)

from ..abstract_servicer import (
    AbstractServicer
)


class UsersServicer(
    users_pb2_grpc.UsersServicer,
    AbstractServicer
):

    pb2_grpc_module = users_pb2_grpc 

    def GetUsers(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        users_list = mongodb.users.get(
            elements_per_page=request.elements_per_page
        )
        return users_list

    def GetUserById(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        user = mongodb.users.get(
            user_id=request.id
        )
        return users_pb2.UserWithoutPassword(
            id=request.id,
            username=user.get_username(),
            email=user.get_email()
        )

    def CreateUser(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        return users_pb2.StringReply(
            string_message="User Create Success"
        )

    def UpdateUser(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        return users_pb2.StringReply(
            string_message="User Update Success"
        )

    def DeleteUser(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        return users_pb2.StringReply(
            string_message="User Delete Success"
        )

