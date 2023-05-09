
for proto_file in $(find . -type f | grep "nodes.") 
do

    dir_path=${proto_file%/*}/
    file_name=${proto_file#*$dir_path}
    
    python -m grpc_tools.protoc \
       -I$dir_path \
        --python_out=$dir_path \
        --pyi_out=$dir_path \
        --grpc_python_out=$dir_path \
        $proto_file

done
