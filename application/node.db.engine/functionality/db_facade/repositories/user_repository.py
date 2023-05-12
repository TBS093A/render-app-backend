from prisma.models import User


class UserRepository(AbstractRepository):

    async def get_list(elements: int, page: int) -> list[User]:
        return await User.prisma().find_many(
            skip=elements * page,
            take=elements
        )

    async def get_by_id(id: int) -> User:
        return await User.prisma().find_unique(
            where={
                'id': id
            }
        )

    async def create(user: User):
        return await User.prisma().create(
            data=user.dict(
                exclude_none=True
            ),
        )

    async def update(user: User):
        return await User.prisma().update(
            where={
                'id': user.dict()['id']
            },
            data=user.dict(
                exclude_none=True
            )
        )

    async def delete(id: int):
        return await User.prisma().delete(
            where={
                'id': id
            }
        )
