# mongo cluster

    # create cluster networks

        echo "###### create db networks"

        docker network create router-server_mongo-router
        docker network create config-servers_mongo-config-and-shards

    echo "###### run db pods"

    if [ -z "${DOCKER_PATH}" ]; 
    then

            # run mongo cluster setup container
                echo "###### run mongo cluster setup container"
                docker-compose -f ./micro-services/mongodb/router-server/docker-compose.yml up -d mongo-cluster-setup
            
            # run mongo config node
                echo "###### run mongo config node"
                docker-compose -f ./micro-services/mongodb/config-servers/docker-compose.yml up -d

            # run mongo shard node
                echo "###### run mongo shard node"
                docker-compose -f ./micro-services/mongodb/shard-servers/docker-compose.yml up -d

        # ps sequence
            echo "###### check ps sequence"
            docker-compose -f ./micro-services/mongodb/config-servers/docker-compose.yml ps
            docker-compose -f ./micro-services/mongodb/shard-servers/docker-compose.yml ps
            docker-compose -f ./micro-services/mongodb/router-server/docker-compose.yml ps 

    else 

            # run mongo cluster setup container
                echo "###### run mongo cluster setup container"
                eval "${DOCKER_PATH} -f ./micro-services/mongodb/router-server/docker-compose.yml up -d mongo-cluster-setup"

            # run mongo config node
                echo "###### run mongo config node"
                eval "${DOCKER_PATH} -f ./micro-services/mongodb/config-servers/docker-compose.yml up -d"

            # run mongo shard node
                echo "###### run mongo shard node"
                eval "${DOCKER_PATH} -f ./micro-services/mongodb/shard-servers/docker-compose.yml up -d"

        # ps sequence
            echo "###### check ps sequence"
            eval "${DOCKER_PATH} -f ./micro-services/mongodb/config-servers/docker-compose.yml ps"
            eval "${DOCKER_PATH} -f ./micro-services/mongodb/shard-servers/docker-compose.yml ps"
            eval "${DOCKER_PATH} -f ./micro-services/mongodb/router-server/docker-compose.yml ps"

    fi

sleep 5

# configuration
    # config config node
        echo "###### configure config pod containers"
        sudo docker exec -it mongo-cluster-setup mongo mongodb://mongo-config-server-00:27017 --eval "rs.initiate( \
            { \
                _id: 'cfgrs', \
                configsvr: true, \
                members: [ \
                    { _id : 0, host : 'mongo-config-server-00:27017' }, \
                    { _id : 1, host : 'mongo-config-server-01:27017' }, \
                    { _id : 2, host : 'mongo-config-server-02:27017' }  \
                ] \
            } \
        )"

        sleep 20
        
        sudo docker exec -it mongo-cluster-setup mongo mongodb://mongo-config-server-00:27017 --eval "rs.status()"

    # config shard node
        echo "###### configure shard pod containers"
        sudo docker exec -it mongo-cluster-setup mongo mongodb://mongo-shard-00-server-00:27017 --eval "rs.initiate( \
            { \
                _id: 'shard-00-rs', \
                members: [ \
                    { _id : 0, host : 'mongo-shard-00-server-00:27017' }, \
                    { _id : 1, host : 'mongo-shard-00-server-01:27017' }, \
                    { _id : 2, host : 'mongo-shard-00-server-02:27017' }  \
                ] \
            } \
        )"

        sleep 20
        
        sudo docker exec -it mongo-cluster-setup mongo mongodb://mongo-shard-00-server-00:27017 --eval "rs.status()"


if [ -z "${DOCKER_PATH}" ]; 
    then

        # run mongo cluster router
            echo "###### run mongo cluster router"
            docker-compose -f ./micro-services/mongodb/router-server/docker-compose.yml up -d

        # ps sequence
            echo "###### check ps sequence"
            docker-compose -f ./micro-services/mongodb/router-server/docker-compose.yml ps            

    else 

        # run mongo cluster router
            echo "###### run mongo cluster router"
            eval "${DOCKER_PATH} -f ./micro-services/mongodb/router-server/docker-compose.yml up -d"

        # ps sequence
            echo "###### check ps sequence"
            eval "${DOCKER_PATH} -f ./micro-services/mongodb/router-server/docker-compose.yml ps"

    fi

# configuration
    # config router
        sleep 5

        echo "###### config router"
        
        sudo docker exec -it mongo-cluster-setup mongo mongodb://mongo-router:27017 --eval "sh.addShard('shard-00-rs/mongo-shard-00-server-00,mongo-shard-00-server-01,mongo-shard-00-server-02')"
        
        sudo docker exec -it mongo-cluster-setup mongo mongodb://mongo-router:27017 --eval "sh.status()"
    
    # config database / table / sharding (for database / table init)
        # echo "###### config database / table / sharding (for database / table init)"
        # sudo docker exec -it mongo-cluster-setup mongo mongodb://mongo-router:27017 --eval "sh.enableSharding('render-app')"
        # sudo docker exec -it mongo-cluster-setup mongo mongodb://mongo-router:27017 --eval "sh.shardCollection('render-app.meta-data', key = { 'PK': 1, 'SK': 1 })"

    # stop mongo cluster setup container
        echo "###### power-off mongo-cluster0setup container"
        sudo docker stop mongo-cluster-setup