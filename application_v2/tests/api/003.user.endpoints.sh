TOKEN=$(
    curl -X POST http://0.0.0.0:9090/auth \
        -F "username=tbs093a_0" \
        -F "password=test123" \
        | jq .access_token | sed 's/"//g'
)

# (a) GET /users/{user_id}
curl -X GET http://0.0.0.0:9090/users/1 \
  -H "Authorization: Bearer $TOKEN"

# (b) PUT /users/{user_id} (change role, for example)
curl -X PUT http://0.0.0.0:9090/users/1 \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "role": "admin"
  }'

# (c) DELETE /users/{user_id}
#curl -X DELETE http://0.0.0.0:9090/users/1 \
#  -H "Authorization: Bearer $TOKEN"